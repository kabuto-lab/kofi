"""Sending the cafe's own words to a guest, one sender per channel.

send_text(customer_id, text) -> {'status': 'sent'|'failed'|'unknown', 'message_id': int|None}.
'failed' means that nothing reached the guest; anything doubtful is 'unknown' and
is never repeated here.
"""
from __future__ import annotations

import re


class TelegramSender:
    """Uses the transport of the running bot from another thread.

    TelegramHTTP keeps no state between requests (a new connection each time,
    only the token and the opener are shared), as for the typing indicator,
    so it needs neither a lock nor a second instance. Nothing else of the
    adapter is touched: its SQLite connections belong to the bot's thread."""

    def __init__(self, adapter):
        self.adapter = adapter

    def send_text(self, customer_id, text):
        from .telegram import split_text
        match = re.fullmatch(r'telegram:([1-9]\d*):([1-9]\d*)', customer_id if isinstance(customer_id, str) else '')
        if match is None or self.adapter.bot_id is None or int(match[1]) != self.adapter.bot_id:
            return {'status': 'failed', 'message_id': None}
        try:
            parts = split_text(text)
        except ValueError:
            parts = []
        status, sent = 'failed', []
        for part in parts:
            try:
                receipt = self.adapter.transport.request('sendMessage', {'chat_id': int(match[2]), 'text': part})
                sent.append(receipt['message_id'])
            except Exception as error:
                # After a delivered part even a clear refusal is not 'failed':
                # the guest has read the beginning, a repeat would double it.
                # By the attribute: under `python -m core.telegram` the transport raises
                # __main__.TelegramError, another class than core.telegram.TelegramError.
                refused = getattr(error, 'uncertain', None) is False and not sent
                status = 'failed' if refused else 'unknown'
                break
        else:
            status = 'sent' if sent else 'failed'
        return {'status': status, 'message_id': sent[-1] if sent else None}


def registry(adapter, services=()):
    """{'telegram': sender[, 'whatsapp': sender]}; services: what start_extensions
    has already started, the WhatsApp one carries its sender as `.sender`."""
    result = {'telegram': TelegramSender(adapter)}
    for service in services:
        sender = getattr(service, 'sender', None)
        if callable(getattr(sender, 'send_text', None)):
            result['whatsapp'] = sender
    return result
