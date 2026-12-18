"""Response shapes copied from Microsoft's public documentation examples (values invented)."""
import base64

TOKEN_OK = {"token_type": "Bearer", "expires_in": 3599, "access_token": "tok-1"}

MESSAGE = {
    "id": "AAMkADhMGAAA=", "receivedDateTime": "2026-12-01T09:15:08Z", "hasAttachments": True,
    "internetMessageId": "<abc@example.test>", "subject": "Spot quote Hamburg to Milan",
    "conversationId": "AAQkADOUpag6yWs=",
    "body": {"contentType": "text", "content": "Please quote 4 pallets, 1200 kg."},
    "from": {"emailAddress": {"name": "Pat Example", "address": "pat@customer.test"}},
}

def attachment(aid, name, ctype, data=b"hello", inline=False, kind="#microsoft.graph.fileAttachment", with_bytes=True):
    a = {"@odata.type": kind, "id": aid, "name": name, "contentType": ctype, "isInline": inline, "size": len(data)}
    if with_bytes:
        a["contentBytes"] = base64.b64encode(data).decode()
    return a

NOTIFICATION = {"value": [{
    "id": "lsgTZMr9KwAAA", "subscriptionId": "sub-1", "clientState": "s3cret-state",
    "changeType": "created", "resource": "users/u1@t1/messages/AAMkADhMGAAA=",
    "tenantId": "t1", "resourceData": {"@odata.type": "#Microsoft.Graph.Message", "id": "AAMkADhMGAAA="},
}]}
