"""Scoped browser access. Only a trusted backend may choose the subject."""
import base64
import binascii
import hmac
import hashlib
import json
import time
from contextvars import ContextVar

from pydantic import BaseModel, Field


owner = ContextVar('job_owner', default='')


class ClientGrant(BaseModel):
    subject: str = Field(min_length=1, max_length=128, pattern=r'^[A-Za-z0-9_.:@-]+$')
    origin: str = Field(max_length=512)
    ttl_seconds: int = Field(default=900, ge=60, le=3600)


def sign(cfg, message):
    return hmac.digest(cfg.access_key.encode(), message.encode(), 'sha256').hex()


def issue(cfg, grant):
    if not cfg.access_key or grant.origin not in cfg.client_origins:
        raise ValueError('请先配置密钥并将第三方站点加入 ASR_CLIENT_ORIGINS。')
    expires = int(time.time()) + grant.ttl_seconds
    identity = hashlib.sha256(json.dumps([grant.origin, grant.subject]).encode()).hexdigest()
    encoded = base64.urlsafe_b64encode(json.dumps([expires, grant.origin, identity]).encode()).decode()
    signature = sign(cfg, 'client-v1:' + encoded)
    return {'token': f'{encoded}.{signature}', 'expires_at': expires}


def authenticate(cfg, token, origin):
    """Return '' for workspace access, a scoped owner for a grant, None for rejection."""
    if not isinstance(token, str) or len(token) > 4096:
        return None
    if not origin:
        return '' if hmac.compare_digest(token.encode(), cfg.access_key.encode()) else None
    if not cfg.access_key or origin not in cfg.client_origins:
        return None
    encoded, _, signature = token.partition('.')
    if not hmac.compare_digest(signature.encode(), sign(cfg, 'client-v1:' + encoded).encode()):
        return None
    try:
        expires, site, identity = json.loads(base64.urlsafe_b64decode(encoded))
        if site == origin and 0 < expires - time.time() <= 3600:
            return identity
    except (ValueError, TypeError, binascii.Error):
        pass
    return None
