"""Locks shared by Telegram outreach and reply tracking."""
import asyncio

send_lock = asyncio.Lock()
