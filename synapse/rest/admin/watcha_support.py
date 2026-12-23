# watcha+
"""Tickets Zammad de l'instance, pour la console d'administration.

Chaque instance a son compte client Zammad local, sans organisation : son jeton
(``zammad_api_token``) ne donne accès qu'aux tickets de ce compte, et Zammad
masque lui-même les notes internes de l'équipe. Le jeton reste sur le serveur :
la console ne parle qu'à Synapse, qui vérifie que la personne administre le
serveur.
"""

import base64
import binascii
import html
import logging
import re
from io import BytesIO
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
CLOSED_STATES = ("closed", "merged")
MAX_ATTACHMENTS = 5
MAX_ATTACHMENT_SIZE = 10 * 1024 * 1024
MAX_ATTACHMENTS_SIZE = 20 * 1024 * 1024
ATTACHMENT_TYPES = (
    "image/png",
    "image/jpeg",
    "image/gif",
    "image/webp",
    "application/pdf",
    "text/plain",
)


def _ticket(ticket: JsonDict) -> JsonDict:
    return {field: ticket.get(field) for field in TICKET_FIELDS}


def _mime_type(attachment: JsonDict) -> str:
    preferences = attachment.get("preferences") or {}
    mime_type = (
        (preferences.get("Content-Type") or preferences.get("Mime-Type") or "")
        .split(";")[0]
        .strip()
        .lower()
    )
    return mime_type if mime_type in ATTACHMENT_TYPES else "application/octet-stream"


INLINE_IMAGE = re.compile(r"/api/v1/ticket_attachment/[0-9]+/([0-9]+)/([0-9]+)")


def _inline_images(article: JsonDict) -> list[int]:
    """Images collées dans le texte d'une réponse Zammad : absentes de la liste des pièces jointes."""
    if "html" not in (article.get("content_type") or ""):
        return []
    found = []
    for article_id, attachment_id in INLINE_IMAGE.findall(article.get("body") or ""):
        if article_id == str(article.get("id")) and int(attachment_id) not in found:
            found.append(int(attachment_id))
    return found


def _article(article: JsonDict) -> JsonDict:
    listed = {a.get("id") for a in article.get("attachments") or []}
    return {
        "id": article.get("id"),
        "sender": article.get("sender"),
        "from": article.get("from") if article.get("sender") == "Agent" else None,
        "body": article.get("body") or "",
        "content_type": article.get("content_type") or "text/plain",
        "created_at": article.get("created_at"),
        "attachments": [
            {
                "id": a.get("id"),
                "filename": a.get("filename"),
                "size": a.get("size"),
                "mime_type": _mime_type(a),
            }
            for a in article.get("attachments") or []
        ]
        + [
            {
                "id": i,
                "filename": f"image-{i}",
                "size": None,
                "mime_type": "image/*",
                "inline": True,
            }
            for i in _inline_images(article)
            if i not in listed
        ],
    }


def _text(body: JsonDict, key: str, limit: int) -> str:
    value = body.get(key)
    if not isinstance(value, str) or not value.strip():
        raise SynapseError(400, f"'{key}' is required", Codes.MISSING_PARAM)
    if len(value) > limit:
        raise SynapseError(400, f"'{key}' is too long", Codes.TOO_LARGE)
    return value.strip()


# Place d'une image dans le texte envoyé par la console ; la n-ième marque reçoit la n-ième image « inline ».
IMAGE_MARK = "\ufffc"
INLINE_TYPES = ("image/png", "image/jpeg")


def _attachments(body: JsonDict) -> list[JsonDict]:
    """Pièces jointes envoyées par la console : [{"filename", "mime_type", "data" (base64), "inline"?}]."""
    attachments = body.get("attachments") or []
    if not isinstance(attachments, list) or len(attachments) > MAX_ATTACHMENTS:
        raise SynapseError(
            400, f"At most {MAX_ATTACHMENTS} attachments", Codes.INVALID_PARAM
        )
    total = 0
    result = []
    for attachment in attachments:
        if not isinstance(attachment, dict):
            raise SynapseError(400, "Invalid attachment", Codes.INVALID_PARAM)
        filename = attachment.get("filename")
        mime_type = attachment.get("mime_type")
        data = attachment.get("data")
        if (
            not isinstance(filename, str)
            or not filename.strip()
            or len(filename) > 200
            or mime_type not in ATTACHMENT_TYPES
            or not isinstance(data, str)
            or (attachment.get("inline") and mime_type not in INLINE_TYPES)
        ):
            raise SynapseError(400, "Invalid attachment", Codes.INVALID_PARAM)
        try:
            size = len(base64.b64decode(data, validate=True))
        except (binascii.Error, ValueError):
            raise SynapseError(400, "Invalid attachment data", Codes.INVALID_PARAM)
        total += size
        if size > MAX_ATTACHMENT_SIZE or total > MAX_ATTACHMENTS_SIZE:
            raise SynapseError(400, "Attachment too large", Codes.TOO_LARGE)
        result.append(
            {
                "filename": filename.strip(),
                "data": data,
                "mime-type": mime_type,
                "inline": bool(attachment.get("inline")),
            }
        )
    return result


def _message(text: str, attachments: list[JsonDict]) -> JsonDict:
    """Le message pour Zammad : du HTML quand des images sont placées dans le texte, que Zammad range
    alors en images collées, sinon du texte brut ; les autres fichiers restent des pièces jointes."""
    images = [a for a in attachments if a["inline"]]
    files = [
        {k: v for k, v in a.items() if k != "inline"}
        for a in attachments
        if not a["inline"]
    ]
    if text.count(IMAGE_MARK) != len(images):
        raise SynapseError(400, "Images do not match the text", Codes.INVALID_PARAM)
    if not images:
        return {"body": text, "content_type": "text/plain", "attachments": files}
    parts = [html.escape(part).replace("\n", "<br>") for part in text.split(IMAGE_MARK)]
    body = parts[0]
    for image, part in zip(images, parts[1:]):
        body += (
            f'<img src="data:{image["mime-type"]};base64,{image["data"]}" '
            'style="max-width: 100%;">' + part
        )
    return {
        "body": f"<div>{body}</div>",
        "content_type": "text/html",
        "attachments": files,
    }


class _ZammadServlet(RestServlet):
    def __init__(self, hs: "HomeServer"):
        super().__init__()
        self.auth = hs.get_auth()
        self.http_client = hs.get_proxied_http_client()
        self.store = hs.get_datastores().main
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
        seen = await self.store.get_support_seen()
        result = []
        for ticket in tickets or []:
            item = _ticket(ticket)
            item["awaiting_reply"] = await self._awaiting_reply(ticket, seen)
            result.append(item)
        return 200, {"url": self.url, "tickets": result}

    async def _awaiting_reply(self, ticket: JsonDict, seen: dict[int, int]) -> bool:
        """Le support a écrit en dernier sur un ticket encore ouvert, et aucun administrateur
        n'a encore ouvert le ticket depuis : il attend l'instance.

        Partagé par tous les administrateurs : il cesse dès que l'un d'eux ouvre le ticket,
        répond ou le clôt.
        """
        if ticket.get("state") in CLOSED_STATES:
            return False
        articles = await self._call(
            "GET",
            f"/ticket_articles/by_ticket/{ticket.get('id')}",
            args={"expand": "true"},
        )
        public = [a for a in articles or [] if not a.get("internal")]
        return (
            bool(public)
            and public[-1].get("sender") == "Agent"
            and int(public[-1].get("id") or 0) > seen.get(int(ticket.get("id") or 0), 0)
        )

    async def on_POST(self, request: SynapseRequest) -> tuple[int, JsonDict]:
        await self._check(request)
        body = parse_json_object_from_request(request)
        title = _text(body, "title", MAX_TITLE)
        text = _text(body, "body", MAX_BODY)
        message = _message(text, _attachments(body))
        ticket = await self._call(
            "POST",
            "/tickets",
            post_json={
                "title": title,
                "group": self.group,
                "article": {
                    "subject": title,
                    **message,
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
        public = [a for a in articles or [] if not a.get("internal")]
        if public and public[-1].get("id"):
            await self.store.set_support_seen(int(ticket_id), int(public[-1]["id"]))
        return 200, {
            "url": self.url,
            "ticket": _ticket(ticket),
            "articles": [_article(a) for a in public],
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
        body = parse_json_object_from_request(request)
        text = _text(body, "body", MAX_BODY)
        message = _message(text, _attachments(body))
        ticket = await self._get_ticket(ticket_id)
        article = await self._call(
            "POST",
            "/ticket_articles",
            post_json={
                "ticket_id": int(ticket_id),
                **message,
                "type": "web",
                "internal": False,
            },
        )
        if ticket.get("state") in ("closed", "pending close"):
            await self._set_state(ticket_id, "open")
        return 200, {"id": article.get("id")}


class WatchaSupportAttachmentServlet(_ZammadServlet):
    """
    GET /_synapse/admin/v1/watcha_support_tickets/<id>/attachments/<article>/<attachment>
    -> {"filename", "mime_type", "data" (base64)}

    Seulement une pièce jointe d'un message public de ce ticket.
    """

    PATTERNS = admin_patterns(
        "/watcha_support_tickets/(?P<ticket_id>[0-9]+)/attachments/"
        "(?P<article_id>[0-9]+)/(?P<attachment_id>[0-9]+)$"
    )

    async def on_GET(
        self,
        request: SynapseRequest,
        ticket_id: str,
        article_id: str,
        attachment_id: str,
    ) -> tuple[int, JsonDict]:
        await self._check(request)
        articles = await self._call(
            "GET", f"/ticket_articles/by_ticket/{ticket_id}", args={"expand": "true"}
        )
        attachment = next(
            (
                a
                for article in articles or []
                if str(article.get("id")) == article_id and not article.get("internal")
                for a in article.get("attachments") or []
                if str(a.get("id")) == attachment_id
            ),
            None,
        )
        if attachment is None:
            inline = any(
                int(attachment_id) in _inline_images(article)
                for article in articles or []
                if str(article.get("id")) == article_id and not article.get("internal")
            )
            if not inline:
                raise NotFoundError("Unknown attachment")
            attachment = {"filename": f"image-{attachment_id}", "inline": True}

        output = BytesIO()
        uri = f"{self.url}/api/v1/ticket_attachment/{ticket_id}/{article_id}/{attachment_id}"
        try:
            _, headers, _, _ = await self.http_client.get_file(
                uri,
                output,
                max_size=MAX_ATTACHMENT_SIZE,
                headers={b"Authorization": [f"Token token={self.token}".encode()]},
            )
        except SynapseError as e:
            logger.warning("Zammad attachment not fetched: %s", e.msg)
            raise SynapseError(502, "Zammad refused the request", e.errcode)
        except Exception as e:
            logger.warning("Zammad attachment not fetched: %s", e)
            raise SynapseError(502, "Zammad is unreachable", Codes.UNKNOWN)
        mime_type = _mime_type(attachment)
        if attachment.get("inline"):
            received = (headers.get(b"Content-Type") or [b""])[0].decode("latin-1")
            mime_type = _mime_type({"preferences": {"Content-Type": received}})
            if not mime_type.startswith("image/"):
                mime_type = "application/octet-stream"
        return 200, {
            "filename": attachment.get("filename"),
            "mime_type": mime_type,
            "data": base64.b64encode(output.getvalue()).decode("ascii"),
        }


# +watcha
