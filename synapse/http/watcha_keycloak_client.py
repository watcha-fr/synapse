import logging
from typing import List, Optional

from jsonschema import validate

from synapse.api.errors import HttpResponseException
from synapse.http.client import SimpleHttpClient
from synapse.util.watcha import ActionStatus, build_log_message

logger = logging.getLogger(__name__)

TOKEN_SCHEMA = {
    "$schema": "http://json-schema.org/draft-04/schema#",
    "description": "Keycloak token schema",
    "type": "object",
    "properties": {
        "access_token": {
            "type": "string",
        },
    },
    "required": ["access_token"],
}

USER_SCHEMA = {
    "$schema": "http://json-schema.org/draft-04/schema#",
    "description": "Keycloak user schema",
    "type": "array",
    "properties": {
        "id": {
            "type": "string",
        },
        "username": {
            "type": "string",
        },
    },
    "required": ["id", "username"],
}


class KeycloakClient(SimpleHttpClient):
    """Interface for talking with Keycloak APIs"""

    def __init__(self, hs):
        super().__init__(hs)

        self.server_url = hs.config.watcha.keycloak_url
        self.realm_name = hs.config.watcha.realm_name
        self.service_account_name = hs.config.watcha.keycloak_service_account_name
        self.service_account_password = (
            hs.config.watcha.keycloak_service_account_password
        )
        self.required_actions = hs.config.watcha.keycloak_required_actions  # watcha+

    async def add_user(
        self,
        password_hash: str,
        email_address: str,
        is_partner: Optional[bool] = False,  # watcha+
        is_admin: Optional[bool] = False,
        keycloak_username: Optional[str] = None,
        keycloak_as_broker: Optional[bool] = False,
        nextcloud_username: Optional[str] = None,  # watcha+
    ):
        """Create a new user

        Args:
            password_hash: The bcrypt hash of the user's password, as for Synapse.
            email_address: The user's email address.
            is_admin: Whether the user is a synapse administrator or not.
            nextcloud_username: readable name to carry in the `nextcloudUsername`
                attribute, which the `nextcloud_username` claim reads at login.
        """

        user = {
            "enabled": True,
            "username": keycloak_username or email_address,
            "email": email_address,
            "attributes": {"locale": ["fr"]},
        }

        # watcha+
        # Sans cet attribut, le gabarit `nextcloud_username_template` retombe
        # sur `sub`, et le compte Nextcloud porte l'UUID pour nom.
        if nextcloud_username:
            user["attributes"]["nextcloudUsername"] = [nextcloud_username]
        # +watcha

        if not keycloak_as_broker:
            user.update(
                {
                    "credentials": [
                        {
                            "type": "password",
                            "secretData": '{{"value":"{}","salt":""}}'.format(
                                password_hash
                            ),
                            "credentialData": '{"hashIterations":-1,"algorithm":"bcrypt"}',
                        }
                    ],
                    # watcha+
                    # Vide sur les instances dont les comptes proviennent d'une
                    # fédération d'identité : l'utilisateur n'a ni mot de passe
                    # ni profil à renseigner côté Keycloak.
                    "requiredActions": self.required_actions,
                    # +watcha
                }
            )

        # watcha!
        # if is_admin:
        #     user["groups"] = ["/admin"]
        #
        # if is_partner:
        #     user["groups"] = ["/partner"]
        # !watcha
        # watcha+
        # Une liste, pas une affectation par statut : le statut partenaire
        # écrasait le groupe `/admin` d'un compte qui portait les deux.
        groups = []
        if is_admin:
            groups.append("/admin")
        if is_partner:
            groups.append("/partner")
        if groups:
            user["groups"] = groups
        # +watcha

        try:
            response = await self.post_json_get_response(
                uri=self._get_endpoint("admin/realms/{}/users", self.realm_name),
                headers=await self._get_header(),
                post_json=user,
            )
        except HttpResponseException as error:
            if error.code == 409:
                logger.warn(build_log_message(log_vars={"error": error, "user": user}))
            raise

        logger.info(build_log_message(status=ActionStatus.SUCCESS))
        return response

    async def set_user_enabled(self, user_id: str, enabled: bool):
        """Enable or disable an existing user, without touching anything else.

        Args:
            user_id: the Keycloak user id
            enabled: True to let the user log in again, False to lock the account
        """

        await self.put_json_get_response(
            uri=self._get_endpoint(
                "admin/realms/{}/users/{}", self.realm_name, user_id
            ),
            headers=await self._get_header(),
            json_body={"enabled": enabled},
        )

        logger.info(
            build_log_message(
                status=ActionStatus.SUCCESS,
                log_vars={"user_id": user_id, "enabled": enabled},
            )
        )

    # watcha+
    async def set_user_in_group(
        self, user_id: str, group_path: str, member: bool
    ) -> bool:
        """Add a user to a group, or take them out of it.

        Both calls are idempotent on Keycloak's side: joining a group the user
        is already in, or leaving one they are not in, answers 204 too.

        Args:
            user_id: the Keycloak user id
            group_path: the group path, e.g. `/admin`
            member: True to add the user to the group, False to remove them

        Returns:
            False if the realm has no such group, True otherwise.
        """
        group_id = await self._get_group_id(group_path)
        if group_id is None:
            logger.warning(
                build_log_message(
                    action="no such Keycloak group",
                    log_vars={"group_path": group_path, "realm": self.realm_name},
                )
            )
            return False

        uri = self._get_endpoint(
            "admin/realms/{}/users/{}/groups/{}", self.realm_name, user_id, group_id
        )
        headers = await self._get_header()
        if member:
            await self.put_json_get_response(uri=uri, json_body={}, headers=headers)
        else:
            await self.delete_get_json(uri=uri, headers=headers)

        logger.info(
            build_log_message(
                status=ActionStatus.SUCCESS,
                log_vars={
                    "user_id": user_id,
                    "group_path": group_path,
                    "member": member,
                },
            )
        )
        return True

    async def _get_group_id(self, group_path: str) -> Optional[str]:
        """The id of a group from its path, or None if the realm lacks it."""
        try:
            group = await self.get_json(
                uri=self._get_endpoint(
                    "admin/realms/{}/group-by-path/{}",
                    self.realm_name,
                    group_path.lstrip("/"),
                ),
                headers=await self._get_header(),
            )
        except HttpResponseException as error:
            if error.code == 404:
                return None
            raise
        return group["id"]

    # +watcha

    async def delete_user(self, user_id):
        """Delete an existing user

        Args:
            user_id: the Keycloak user id
        """

        await self.delete_get_json(
            uri=self._get_endpoint(
                "admin/realms/{}/users/{}", self.realm_name, user_id
            ),
            headers=await self._get_header(),
        )

    async def get_user_by_email(self, email) -> dict:
        """Get a specific Keycloak user.

        Returns:
            dict
            https://www.keycloak.org/docs-api/11.0/rest-api/#_userrepresentation
        """

        response = await self.get_json(
            uri=self._get_endpoint("admin/realms/{}/users", self.realm_name),
            headers=await self._get_header(),
            args={"email": email, "exact": "true"},
        )

        validate(response, USER_SCHEMA)

        return response[0]

    # watcha+
    async def is_member_of_group(self, user_id: str, group_name: str) -> bool:
        """Whether a Keycloak user belongs to a top-level group.

        Args:
            user_id: the Keycloak user id
            group_name: the group name, without the leading slash
        """

        groups = await self.get_json(
            uri=self._get_endpoint(
                "admin/realms/{}/users/{}/groups", self.realm_name, user_id
            ),
            headers=await self._get_header(),
            args={"briefRepresentation": "true"},
        )

        return any(
            group.get("path") == "/" + group_name for group in groups or []
        )
    # +watcha

    async def get_users(self) -> List[dict]:
        """Get a list of Keycloak users.

        Returns:
            Each user as a dictionary.
        """

        response = await self.get_json(
            uri=self._get_endpoint("admin/realms/{}/users", self.realm_name),
            headers=await self._get_header(),
        )

        validate(response, USER_SCHEMA)

        return response

    async def update_user(self, user_id, attributes):
        """Update specific attribute of a Keycloak user

        Args:
            user_id: the Keycloak user id
        """

        await self.put_json(
            uri=self._get_endpoint(
                "admin/realms/{}/users/{}", self.realm_name, user_id
            ),
            headers=await self._get_header(),
            json_body={"attributes": attributes},
        )

    async def _get_header(self):
        access_token = await self._get_access_token()
        return {"Authorization": ["Bearer {}".format(access_token)]}

    async def _get_access_token(self):
        """Get the realm Keycloak access token in order to use Keycloak Admin API.

        Returns:
            The realm Keycloak access token.
        """

        response = await self.post_urlencoded_get_json(
            uri=self._get_endpoint(
                "realms/{}/protocol/openid-connect/token", self.realm_name
            ),
            args={
                "client_id": "admin-cli",
                "grant_type": "password",
                "username": self.service_account_name,
                "password": self.service_account_password,
            },
        )

        validate(response, TOKEN_SCHEMA)

        return response["access_token"]

    def _get_endpoint(self, path, *args):
        if args:
            path = path.format(*args)
        return "{}/{}".format(self.server_url, path)
