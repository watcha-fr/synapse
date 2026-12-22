# watcha+
"""Tickets Zammad de l'instance, pour la console d'administration.

Chaque instance a son compte client Zammad local, sans organisation : son jeton
(``zammad_api_token``) ne donne accès qu'aux tickets de ce compte, et Zammad
masque lui-même les notes internes de l'équipe. Le jeton reste sur le serveur :
la console ne parle qu'à Synapse, qui vérifie que la personne administre le
serveur.
"""

import logging
from typing import TYPE_CHECKING, Any

from synapse.api.errors import Codes, HttpResponseException, NotFoundError, SynapseError
from synapse.http.servlet import RestServlet, parse_json_object_from_request
from synapse.http.site import SynapseRequest
from synapse.rest.admin._base import admin_patterns, assert_requester_is_admin
from synapse.types import JsonDict

if TYPE_CHECKING:
    from synapse.server import HomeServer

logger = logging.getLogger(__name__)

TICKET_FIELDS = (
    "id",
    "number",
    "title",
    "state",
    "created_at",
    "updated_at",
    "last_contact_agent_at",
    "article_count",
)
MAX_TITLE = 200
MAX_BODY = 10000
STATES = ("open", "closed")


def _ticket(ticket: JsonDict) -> JsonDict:
    return {field: ticket.get(field) for field in TICKET_FIELDS}


def _article(article: JsonDict) -> JsonDict:
    return {
        "id": article.get("id"),
        "sender": article.get("sender"),
        "from": article.get("from") if article.get("sender") == "Agent" else None,
        "body": article.get("body") or "",
        "content_type": article.get("content_type") or "text/plain",
        "created_at": article.get("created_at"),
        "attachments": [
            {"filename": a.get("filename"), "size": a.get("size")}
            for a in article.get("attachments") or []
        ],
    }


def _text(body: JsonDict, key: str, limit: int) -> str:
    value = body.get(key)
    if not isinstance(value, str) or not value.strip():
        raise SynapseError(400, f"'{key}' is required", Codes.MISSING_PARAM)
    if len(value) > limit:
        raise SynapseError(400, f"'{key}' is too long", Codes.TOO_LARGE)
    return value.strip()


class _ZammadServlet(RestServlet):
    def __init__(self, hs: "HomeServer"):
        super().__init__()
        self.auth = hs.get_auth()
        self.http_client = hs.get_proxied_http_client()
        config = hs.config.watcha
        self.url = config.zammad_url
        self.token = config.zammad_api_token
        self.group = config.zammad_group

    async def _check(self, request: SynapseRequest) -> None:
        await assert_requester_is_admin(self.auth, request)
        if not (self.url and self.token):
            raise NotFoundError("Zammad support is not configured on this server")

    async def _call(self, method: str, path: str, **kwargs: Any) -> Any:
        uri = f"{self.url}/api/v1{path}"
        headers = {b"Authorization": [f"Token token={self.token}".encode()]}
        try:
            if method == "GET":
                return await self.http_client.get_json(uri, headers=headers, **kwargs)
            if method == "PUT":
                return await self.http_client.put_json(uri, headers=headers, **kwargs)
            return await self.http_client.post_json_get_json(
                uri, headers=headers, **kwargs
            )
        except HttpResponseException as e:
            if e.code in (403, 404) and path.startswith(
                ("/tickets/", "/ticket_articles/")
            ):
                raise NotFoundError("Unknown ticket")
            logger.warning("Zammad answered %s on %s %s", e.code, method, path)
            raise SynapseError(502, "Zammad refused the request", Codes.UNKNOWN)
        except Exception as e:
            logger.warning("Zammad unreachable on %s %s: %s", method, path, e)
            raise SynapseError(502, "Zammad is unreachable", Codes.UNKNOWN)

    async def _get_ticket(self, ticket_id: str) -> JsonDict:
        return await self._call("GET", f"/tickets/{ticket_id}", args={"expand": "true"})

    async def _set_state(self, ticket_id: str, state: str) -> JsonDict:
        return await self._call(
            "PUT", f"/tickets/{ticket_id}", json_body={"state": state}
        )


class WatchaSupportTicketsServlet(_ZammadServlet):
    """
    - GET  /_synapse/admin/v1/watcha_support_tickets : les tickets de l'instance
    - POST /_synapse/admin/v1/watcha_support_tickets : {"title", "body"} -> nouveau ticket

    404 si le support n'est pas configuré sur ce serveur.
    """

    PATTERNS = admin_patterns("/watcha_support_tickets$")

    async def on_GET(self, request: SynapseRequest) -> tuple[int, JsonDict]:
        await self._check(request)
        tickets = await self._call(
            "GET",
            "/tickets",
            args={
                "expand": "true",
                "per_page": "100",
                "sort_by": "updated_at",
                "order_by": "desc",
            },
        )
        return 200, {"url": self.url, "tickets": [_ticket(t) for t in tickets or []]}

    async def on_POST(self, request: SynapseRequest) -> tuple[int, JsonDict]:
        await self._check(request)
        body = parse_json_object_from_request(request)
        title = _text(body, "title", MAX_TITLE)
        text = _text(body, "body", MAX_BODY)
        ticket = await self._call(
            "POST",
            "/tickets",
            post_json={
                "title": title,
                "group": self.group,
                "article": {
                    "subject": title,
                    "body": text,
                    "content_type": "text/plain",
                    "type": "web",
                    "internal": False,
                },
            },
        )
        logger.info("Support ticket %s created", ticket.get("number"))
        return 200, {"id": ticket.get("id"), "number": ticket.get("number")}


class WatchaSupportTicketServlet(_ZammadServlet):
    """
    - GET /_synapse/admin/v1/watcha_support_tickets/<id> : le ticket et ses messages
    - PUT /_synapse/admin/v1/watcha_support_tickets/<id> : {"state": "open"|"closed"}
    """

    PATTERNS = admin_patterns("/watcha_support_tickets/(?P<ticket_id>[0-9]+)$")

    async def on_GET(
        self, request: SynapseRequest, ticket_id: str
    ) -> tuple[int, JsonDict]:
        await self._check(request)
        ticket = await self._get_ticket(ticket_id)
        articles = await self._call(
            "GET", f"/ticket_articles/by_ticket/{ticket_id}", args={"expand": "true"}
        )
        return 200, {
            "url": self.url,
            "ticket": _ticket(ticket),
            "articles": [_article(a) for a in articles or [] if not a.get("internal")],
        }

    async def on_PUT(
        self, request: SynapseRequest, ticket_id: str
    ) -> tuple[int, JsonDict]:
        await self._check(request)
        state = parse_json_object_from_request(request).get("state")
        if state not in STATES:
            raise SynapseError(
                400, "'state' must be open or closed", Codes.INVALID_PARAM
            )
        await self._get_ticket(ticket_id)
        ticket = await self._set_state(ticket_id, state)
        return 200, {"ticket": _ticket(ticket)}


class WatchaSupportTicketArticlesServlet(_ZammadServlet):
    """
    POST /_synapse/admin/v1/watcha_support_tickets/<id>/articles : {"body"} -> réponse

    Une réponse rouvre le ticket s'il était clos.
    """

    PATTERNS = admin_patterns("/watcha_support_tickets/(?P<ticket_id>[0-9]+)/articles$")

    async def on_POST(
        self, request: SynapseRequest, ticket_id: str
    ) -> tuple[int, JsonDict]:
        await self._check(request)
        text = _text(parse_json_object_from_request(request), "body", MAX_BODY)
        ticket = await self._get_ticket(ticket_id)
        article = await self._call(
            "POST",
            "/ticket_articles",
            post_json={
                "ticket_id": int(ticket_id),
                "body": text,
                "content_type": "text/plain",
                "type": "web",
                "internal": False,
            },
        )
        if ticket.get("state") in ("closed", "pending close"):
            await self._set_state(ticket_id, "open")
        return 200, {"id": article.get("id")}


# +watcha
