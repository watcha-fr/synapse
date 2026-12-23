import calendar
import inspect
import json
import logging
import subprocess
import time
from collections import defaultdict
from datetime import datetime

from synapse.storage._base import SQLBaseStore
from synapse.storage.database import DatabasePool
from synapse.util.watcha import build_log_message

logger = logging.getLogger(__name__)

SETUP_PROPERTIES_PATH = "/etc/watcha.conf"


def _caller_name():
    """returns the name of the function calling the one calling this one"""
    try:
        return inspect.stack()[2][3]
    except IndexError:
        # seems to happen (related to iPython install ?)
        return "<unknown function>"


class AdministrationStore(SQLBaseStore):
    def __init__(self, database: DatabasePool, db_conn, hs):
        super().__init__(database, db_conn, hs)
        self.hs = hs
        self.clock = hs.get_clock()
        self.db_pool.updates.register_background_update_handler(
            "watcha_user_last_seen_fill", self._fill_user_last_seen
        )

    async def _fill_user_last_seen(self, progress: dict, batch_size: int) -> int:
        """Remplit watcha_user_last_seen avec ce que la base garde déjà : appareils,
        journal des connexions, visites quotidiennes et adhésions faites par le compte.
        Rien pour un compte effacé (RGPD)."""
        last_user_id = progress.get("last_user_id", "")

        def _fill_txn(txn) -> int:
            txn.execute(
                "SELECT name FROM users WHERE name > ? ORDER BY name LIMIT ?",
                (last_user_id, batch_size),
            )
            names = [row[0] for row in txn.fetchall()]
            if not names:
                return 0
            bounds = (last_user_id, names[-1])
            # WHERE avant ON CONFLICT : sans lui, SQLite lit mal un INSERT ... SELECT
            txn.execute(
                """
                INSERT INTO watcha_user_last_seen (user_id, last_seen_ts)
                SELECT user_id, last_seen_ts FROM (
                    SELECT seen.user_id, MAX(seen.ts) AS last_seen_ts
                    FROM (
                        SELECT user_id, last_seen AS ts FROM devices
                        WHERE user_id > ? AND user_id <= ?
                        UNION ALL
                        SELECT user_id, last_seen FROM user_ips
                        WHERE user_id > ? AND user_id <= ?
                        UNION ALL
                        SELECT user_id, timestamp FROM user_daily_visits
                        WHERE user_id > ? AND user_id <= ?
                        UNION ALL
                        SELECT m.user_id, e.origin_server_ts
                        FROM room_memberships AS m
                        INNER JOIN events AS e USING (event_id)
                        WHERE m.user_id > ? AND m.user_id <= ? AND m.sender = m.user_id
                    ) AS seen
                    INNER JOIN users ON users.name = seen.user_id
                    WHERE NOT EXISTS (
                        SELECT 1 FROM erased_users AS eu WHERE eu.user_id = seen.user_id
                    )
                    GROUP BY seen.user_id
                ) AS latest
                WHERE last_seen_ts IS NOT NULL
                ON CONFLICT (user_id) DO NOTHING
                """,
                bounds * 4,
            )
            self.db_pool.updates._background_update_progress_txn(
                txn, "watcha_user_last_seen_fill", {"last_user_id": names[-1]}
            )
            return len(names)

        done = await self.db_pool.runInteraction("_fill_user_last_seen", _fill_txn)
        if not done:
            await self.db_pool.updates._end_background_update(
                "watcha_user_last_seen_fill"
            )
        return done

    async def get_support_seen(self) -> dict[int, int]:
        """Dernier message du support vu par un administrateur, par ticket Zammad."""
        rows = await self.db_pool.simple_select_list(
            table="watcha_support_seen",
            keyvalues=None,
            retcols=("ticket_id", "article_id"),
            desc="get_support_seen",
        )
        return {int(ticket_id): int(article_id) for ticket_id, article_id in rows}

    async def set_support_seen(self, ticket_id: int, article_id: int) -> None:
        await self.db_pool.simple_upsert(
            table="watcha_support_seen",
            keyvalues={"ticket_id": ticket_id},
            values={"article_id": article_id},
            desc="set_support_seen",
        )

    async def _get_new_rooms(self):
        """Retrieve a list of rooms that have recevied m.room.create event during the last week

        Returns:
            A list of room_id
        """

        # watcha : seuil calculé en Python (EXTRACT(EPOCH FROM now()) est Postgres-only
        # et casse sur SQLite). On utilise l'horloge murale réelle (time.time()),
        # équivalent exact de now() côté Postgres, portable et prod-fidèle.
        week_ago_ms = int(time.time() * 1000) - (3600 * 24 * 7 * 1000)

        def _get_new_rooms_txn(txn):
            txn.execute(
                """
                SELECT DISTINCT room_id
                FROM events
                WHERE type = 'm.room.create'
                    AND received_ts >= ?
            """,
                (week_ago_ms,),
            )

            return [rooms[0] for rooms in txn.fetchall()]

        return await self.db_pool.runInteraction("_get_new_rooms", _get_new_rooms_txn)

    async def _get_active_rooms(self):
        """Retrieve a list of rooms that have recevied some message during the last week

        Returns:
            A list of room_id
        """

        # watcha : seuil calculé en Python (EXTRACT(EPOCH FROM now()) est Postgres-only
        # et casse sur SQLite). On utilise l'horloge murale réelle (time.time()),
        # équivalent exact de now() côté Postgres, portable et prod-fidèle.
        week_ago_ms = int(time.time() * 1000) - (3600 * 24 * 7 * 1000)

        def _get_active_rooms_txn(txn):
            txn.execute(
                """
                SELECT DISTINCT room_id
                FROM events
                WHERE type = 'm.room.message'
                    AND received_ts >= ?
            """,
                (week_ago_ms,),
            )

            return [rooms[0] for rooms in txn.fetchall()]

        return await self.db_pool.runInteraction(
            "_get_active_rooms", _get_active_rooms_txn
        )

    async def _get_dm_rooms(self):
        """Retrieve a list of rooms that have m.direct flag on account_data and with exactly two joinned or invited members

        Returns:
            A list of room_id
        """
        members_by_room = await self.members_by_room()

        dm_rooms_by_member = await self.db_pool.simple_select_onecol(
            table="account_data",
            keyvalues={"account_data_type": "m.direct"},
            retcol="content",
        )

        dm_rooms = list(
            {
                room
                for row in dm_rooms_by_member
                for member_rooms in json.loads(row).values()
                for room in member_rooms
                if room in members_by_room and len(members_by_room[room]) == 2
            }
        )

        return dm_rooms

    async def _get_room_count_per_type(self):
        """Retrieve a dict of number of active and non active rooms per type (direct message room, regular room).

        Returns:
            A dict of integers
        """
        members_by_room = await self.members_by_room()
        dm_rooms = await self._get_dm_rooms()
        new_rooms = await self._get_new_rooms()
        active_rooms = await self._get_active_rooms()

        active_rooms = set(active_rooms).union(new_rooms)

        all_rooms = await self.db_pool.simple_select_onecol(
            table="rooms",
            keyvalues=None,
            retcol="room_id",
        )

        regular_rooms = set(all_rooms) & set(members_by_room.keys()) - set(dm_rooms)

        result = {
            "dm_room_count": len(dm_rooms),
            "active_dm_room_count": len(set(dm_rooms).intersection(active_rooms)),
            "regular_room_count": len(regular_rooms),
            "active_regular_room_count": len(regular_rooms.intersection(active_rooms)),
        }

        return result

    async def _get_users_stats(self):
        """Retrieve the count of users per role (administrators, members and partners) and some stats about activity of users

        Used for Watcha admin console.

        Returns:
            A dict of integers
        """

        administrators_users = await self._get_user_admin()
        number_of_administrators = len(administrators_users)

        now = int(self.clock.time())
        now_datetime = datetime.fromtimestamp(now)

        MS_PER_DAY = 24 * 3600
        WEEK_TRESHOLD = (now - 7 * MS_PER_DAY) * 1000
        MONTH_TRESHOLD = (
            now
            - calendar.monthrange(now_datetime.year, now_datetime.month)[1] * MS_PER_DAY
        ) * 1000

        def _get_users_stats_txn(txn):
            txn.execute(
                """
                SELECT COUNT(*) as count
                FROM users
                WHERE is_partner = 0
                    AND admin = 0
                    AND deactivated = 0
            """
            )
            collaborators_users = txn.fetchone()

            txn.execute(
                """
                SELECT COUNT(*) as count
                FROM users
                WHERE is_partner = 1
                    AND admin = 0
                    AND deactivated = 0
            """
            )
            partner_users = txn.fetchone()

            txn.execute(
                """
                SELECT
                    user_id
                    , max(last_seen)
                FROM user_ips
                GROUP BY user_id;
            """
            )
            last_seen_ts_per_users = txn.fetchall()

            return collaborators_users, partner_users, last_seen_ts_per_users

        users = await self.db_pool.runInteraction(
            "_get_users_stats", _get_users_stats_txn
        )

        number_of_collaborators = users[0][0]
        number_of_partners = users[1][0]
        last_seen_ts_per_users = users[2]

        last_month_logged_users = [
            user_ts[0]
            for user_ts in last_seen_ts_per_users
            if user_ts[1] > MONTH_TRESHOLD
        ]

        last_week_logged_users = [
            user_ts[0]
            for user_ts in last_seen_ts_per_users
            if user_ts[1] > WEEK_TRESHOLD
        ]

        return {
            "administrators_users": administrators_users,
            "users_per_role": {
                "administrators": number_of_administrators,
                "collaborators": number_of_collaborators,
                "partners": number_of_partners,
            },
            "connected_users": {
                "number_of_users_logged_at_least_once": number_of_collaborators
                + number_of_partners
                + number_of_administrators,
                "number_of_last_month_logged_users": len(last_month_logged_users),
                "number_of_last_week_logged_users": len(last_week_logged_users),
            },
        }

    async def _get_server_state(self):
        """Retrieve informations about server (disk usage, install and upgrade date, version)

        Used for Watcha admin console.

        Returns:
            A dict of strings
        """
        setup_properties = {}

        try:
            setup_properties = self._get_install_information_from_file()
        except FileNotFoundError:
            logger.info("[watcha] read file %s - failed" % SETUP_PROPERTIES_PATH)

        return {
            "disk_usage": await self._get_disk_usage(),
            "watcha_release": setup_properties.get("watcha_release", ""),
            "upgrade_date": setup_properties.get("upgrade_date", ""),
            "install_date": setup_properties.get("install_date", ""),
        }

    def _get_install_information_from_file(self):
        """Get watcha version number, last upgrade date and install date from watcha config file"""

        setup_properties = {}
        expected_labels = ("WATCHA_RELEASE", "UPGRADE_DATE", "INSTALL_DATE")

        with open(SETUP_PROPERTIES_PATH, "r") as file:
            for line in file:
                property_label, property_value = line.split("=")
                if property_label in expected_labels:
                    property_label = property_label.lower()
                    setup_properties[property_label] = property_value.rstrip("\n")

        return setup_properties

    async def _get_disk_usage(self):
        """Recover data volume from media files"""

        try:
            completed_process = subprocess.run(
                ["du", "-bsh", self.hs.config.media.media_store_path],
                stdout=subprocess.PIPE,
                timeout=3,
                check=True,
            )
        except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as e:
            logger.warn(build_log_message(log_vars={"error": e}))
            return

        stdout = completed_process.stdout
        try:
            stdout = stdout.decode()
        except AttributeError as e:
            logger.warn(build_log_message(log_vars={"error": e}))
            return

        tokens = stdout.split("\t")
        if len(tokens) == 1:
            logger.warn(build_log_message(log_vars={"error": e}))
            return

        disk_usage = tokens[0]
        return disk_usage

    async def watcha_user_list(self):
        """Retrieve a list of all users with some informations.

        Used for Watcha admin console.

        Returns:
            A list of tuples which contains users informations
        """

        def watcha_user_list_txn(txn):
            FIELDS = [
                "user_id",
                "email_address",
                "display_name",
                "is_partner",
                "is_admin",
                "last_seen",
                "creation_ts",
            ]

            SQL_USER_LIST = """
                SELECT
                    users.name,
                    user_email.address,
                    profiles.displayname,
                    users.is_partner,
                    users.admin,
                    users_last_seen.last_seen,
                    users.creation_ts * 1000 AS creation_ts
                FROM users
                LEFT JOIN (
                    SELECT
                        t.user_id,
                        t.address
                    FROM user_threepids AS t
                    WHERE t.medium = 'email'
                ) AS user_email ON users.name = user_email.user_id
                LEFT JOIN (
                    SELECT
                        user_ips.user_id,
                        MAX(user_ips.last_seen) AS last_seen
                    FROM user_ips
                    GROUP BY user_ips.user_id
                ) AS users_last_seen ON users_last_seen.user_id = users.name
                LEFT JOIN profiles ON profiles.full_user_id = users.name
                WHERE users.deactivated = 0
                GROUP BY 
                    users.name, 
                    user_email.address, 
                    profiles.displayname, 
                    users.is_partner, 
                    users.admin, 
                    users_last_seen.last_seen, 
                    users.creation_ts
            """

            txn.execute(SQL_USER_LIST)
            result = txn.fetchall()

            return [dict(zip(FIELDS, user)) for user in result]

        users = await self.db_pool.runInteraction(
            "watcha_user_list", watcha_user_list_txn
        )

        return users

    async def members_by_room(self):
        """Retrieve a list of all users with membership 'join' or 'invite' for each rooms.

        Does not concerned empty rooms.

        Returns:
            A dict with room_id as key and list of user_id as value.
        """

        def members_by_room_txn(txn):
            txn.execute(
                """
                SELECT
                    room_id
                    , state_key
                    , membership
                FROM current_state_events
                WHERE type = 'm.room.member'
                    AND (membership = 'join' OR membership = 'invite');
            """
            )

            return txn.fetchall()

        room_memberships = await self.db_pool.runInteraction(
            "members_by_room", members_by_room_txn
        )
        membership_by_room = defaultdict(list)
        for room_id, user_id, membership in room_memberships:
            membership_by_room[room_id].append((user_id, membership))

        return {
            room_id: list(
                {
                    user_id
                    for user_id, membership in members
                    if membership in ["join", "invite"]
                }
                - {user_id for user_id, membership in members if membership == "leave"}
            )
            for room_id, members in membership_by_room.items()
        }

    async def watcha_room_list(self):
        """Retrieve a list of rooms with some informations for each one (room_id, creator, name, members, type and status).

        Used for Watcha admin console.

        Returns:
            A list of dict for each rooms.
        """

        def watcha_room_list_txn(txn):
            txn.execute(
                """
                SELECT
                    rooms.room_id
                    , rooms.creator
                    , room_stats_state.name
                FROM rooms
                    LEFT JOIN room_stats_state
                        ON room_stats_state.room_id = rooms.room_id
                ORDER BY rooms.room_id ASC;
            """
            )

            return txn.fetchall()

        rooms = await self.db_pool.runInteraction(
            "watcha_room_list", watcha_room_list_txn
        )
        members_by_room = await self.members_by_room()
        new_rooms = await self._get_new_rooms()
        active_rooms = await self._get_active_rooms()
        dm_rooms = await self._get_dm_rooms()

        return [
            {
                "room_id": room_id,
                "creator": creator,
                "name": name,
                "members": members_by_room[room_id],
                "type": "dm_room" if room_id in dm_rooms else "regular_room",
                "status": "new"
                if room_id in new_rooms
                else "active"
                if room_id in active_rooms
                else "inactive",
            }
            for room_id, creator, name in rooms
            if room_id
            in members_by_room  # don't show empty room (and avoid a possible exception)
        ]

    async def _update_user(self, user_id, **updatevalues):
        # watcha : mise à jour + invalidation des caches impactés. is_server_admin
        # est @cached : sans invalidation, le rôle admin resterait périmé après un
        # changement de rôle (cf. set_server_admin upstream).
        def _update_user_txn(txn):
            count = self.db_pool.simple_update_txn(
                txn, "users", {"name": user_id}, updatevalues
            )
            self._invalidate_cache_and_stream(txn, self.get_user_by_id, (user_id,))
            self._invalidate_cache_and_stream(txn, self.is_server_admin, (user_id,))
            return count

        return await self.db_pool.runInteraction(_caller_name(), _update_user_txn)

    async def update_user_role(self, user_id, role):
        if role == "collaborator":
            return await self._update_user(user_id, admin=0, is_partner=0)
        elif role == "administrator":
            return await self._update_user(user_id, admin=1, is_partner=0)
        elif role == "partner":
            return await self._update_user(user_id, admin=0, is_partner=1)

    async def _get_user_admin(self):
        def _get_user_admin_txn(txn):
            txn.execute(
                """
                SELECT
                    users.name
                    , user_emails.address
                    , user_directory.display_name
                FROM users
                    LEFT JOIN (
                        SELECT
                            user_threepids.user_id
                            , user_threepids.address
                        FROM user_threepids
                        WHERE user_threepids.medium = "email") AS user_emails
                        ON user_emails.user_id = users.name
                LEFT JOIN user_directory ON users.name = user_directory.user_id
                WHERE users.admin = 1
                    AND users.deactivated = 0;
            """
            )

            return txn.fetchall()

        admins = await self.db_pool.runInteraction(
            "_get_user_admin", _get_user_admin_txn
        )
        admins = [
            {"user_id": element[0], "email": element[1], "displayname": element[2]}
            for element in admins
        ]

        return admins

    async def watcha_admin_stats(self):
        user_stats = await self._get_users_stats()
        room_stats = await self._get_room_count_per_type()
        server_stats = await self._get_server_state()

        return {
            "users": user_stats,
            "rooms": room_stats,
            "server": server_stats,
        }
