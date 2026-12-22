# watcha+
"""Tickets Zammad de l'instance, pour la console d'administration.

Le jeton Zammad reste sur le serveur : la console ne parle qu'à Synapse, qui
vérifie que la personne administre le serveur, puis ne lit et ne crée que des
tickets de l'organisation Zammad de l'instance (``zammad_organization``).

Le compte Zammad du jeton lit les tickets et en crée, sans pouvoir modifier
ceux qui existent. Un ticket est créé au nom de l'administrateur connecté,
retrouvé dans Zammad par son adresse e-mail Synapse : jamais d'après ce
qu'envoie le navigateur.
"""

import logging
from typing import TYPE_CHECKING, Any

from synapse.api.errors import Codes, HttpResponseException, NotFoundError, SynapseError
from synapse.http.servlet import RestServlet, parse_json_object_from_request
from synapse.http.site import SynapseRequest
from synapse.rest.admin._base import (
    admin_patterns,
    assert_requester_is_admin,
    assert_user_is_admin,
)
from synapse.types import JsonDict
from synapse.util import SYNAPSE_VERSION

if TYPE_CHECKING:
    from synapse.server import HomeServer

logger = logging.getLogger(__name__)

TICKET_FIELDS = (
    "id",
    "number",
    "title",
    "state",
    "priority",
    "customer",
    "created_at",
    "updated_at",
    "last_contact_at",
)
MAX_TITLE = 200
MAX_DESCRIPTION = 10000


class WatchaSupportTicketsServlet(RestServlet):
    """
    - GET  /_synapse/admin/v1/watcha_support_tickets : les 50 derniers tickets de l'instance
    - POST /_synapse/admin/v1/watcha_support_tickets : {"title", "description"} -> nouveau ticket

    404 si le support n'est pas configuré sur ce serveur.
    """

    PATTERNS = admin_patterns("/watcha_support_tickets$")

    def __init__(self, hs: "HomeServer"):
        super().__init__()
        self.auth = hs.get_auth()
        self.store = hs.get_datastores().main
        self.http_client = hs.get_proxied_http_client()
        self.server_name = hs.hostname
        config = hs.config.watcha
        self.url = config.zammad_url
        self.token = config.zammad_api_token
        self.organization = config.zammad_organization
        self.group = config.zammad_group

    def _check_configured(self) -> None:
        if not (self.url and self.token and self.organization):
            raise NotFoundError("Zammad support is not configured on this server")

    @property
    def _headers(self) -> dict[bytes, list[bytes]]:
        return {b"Authorization": [f"Token token={self.token}".encode()]}

    async def _call(self, method: str, path: str, **kwargs: Any) -> Any:
        uri = f"{self.url}/api/v1{path}"
        try:
            if method == "GET":
                return await self.http_client.get_json(
                    uri, headers=self._headers, **kwargs
                )
            return await self.http_client.post_json_get_json(
                uri, headers=self._headers, **kwargs
            )
        except HttpResponseException as e:
            logger.warning("Zammad answered %s on %s %s", e.code, method, path)
            raise SynapseError(502, "Zammad refused the request", Codes.UNKNOWN)
        except Exception as e:
            logger.warning("Zammad unreachable on %s %s: %s", method, path, e)
            raise SynapseError(502, "Zammad is unreachable", Codes.UNKNOWN)

    async def _organization_id(self) -> int:
        organizations = await self._call(
            "GET",
            "/organizations/search",
            args={"query": self.organization, "limit": "20"},
        )
        for organization in organizations or []:
            if organization.get("name") == self.organization:
                return organization["id"]
        raise NotFoundError("Zammad organization not found")

    async def on_GET(self, request: SynapseRequest) -> tuple[int, JsonDict]:
        await assert_requester_is_admin(self.auth, request)
        self._check_configured()
        organization_id = await self._organization_id()
        tickets = await self._call(
            "GET",
            "/tickets/search",
            args={
                "condition[ticket.organization_id][operator]": "is",
                "condition[ticket.organization_id][value]": str(organization_id),
                "expand": "true",
                "limit": "50",
                "sort_by": "updated_at",
                "order_by": "desc",
            },
        )
        return 200, {
            "url": self.url,
            "organization": self.organization,
            "tickets": [
                {field: ticket.get(field) for field in TICKET_FIELDS}
                for ticket in tickets or []
                if ticket.get("organization_id") in (None, organization_id)
            ],
        }

    async def on_POST(self, request: SynapseRequest) -> tuple[int, JsonDict]:
        requester = await self.auth.get_user_by_req(request)
        await assert_user_is_admin(self.auth, requester)
        self._check_configured()

        body = parse_json_object_from_request(request)
        title = str(body.get("title") or "").strip()
        description = str(body.get("description") or "").strip()
        if not title or not description:
            raise SynapseError(
                400, "A title and a description are required", Codes.MISSING_PARAM
            )
        if len(title) > MAX_TITLE or len(description) > MAX_DESCRIPTION:
            raise SynapseError(
                400, "The title or the description is too long", Codes.TOO_LARGE
            )

        user_id = requester.user.to_string()
        emails = [
            threepid.address.lower()
            for threepid in await self.store.user_get_threepids(user_id)
            if threepid.medium == "email"
        ]
        if not emails:
            raise SynapseError(
                409, "This account has no e-mail address", "WATCHA_NO_EMAIL"
            )

        customer_id = None
        for email in emails:
            users = await self._call(
                "GET", "/users/search", args={"query": email, "limit": "10"}
            )
            for user in users or []:
                if (user.get("email") or "").lower() == email:
                    customer_id = user["id"]
                    break
            if customer_id:
                break
        if customer_id is None:
            raise SynapseError(
                409,
                "No support account for this e-mail address: sign in to the support portal once",
                "WATCHA_NOT_IN_SUPPORT",
            )

        organization_id = await self._organization_id()
        signature = (
            f"\n\n--\nEnvoyé depuis la console d'administration de {self.server_name} "
            f"(Synapse {SYNAPSE_VERSION}) par {user_id}."
        )
        ticket = await self._call(
            "POST",
            "/tickets",
            post_json={
                "title": title,
                "group": self.group,
                "customer_id": customer_id,
                "organization_id": organization_id,
                "article": {
                    "subject": title,
                    "body": description + signature,
                    "content_type": "text/plain",
                    "type": "web",
                    "sender": "Customer",
                    "origin_by_id": customer_id,
                    "internal": False,
                },
            },
        )
        logger.info("Support ticket %s created for %s", ticket.get("number"), user_id)
        return 200, {
            "id": ticket.get("id"),
            "number": ticket.get("number"),
            "url": self.url,
        }


# +watcha
