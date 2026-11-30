import asyncio
import logging
import smtplib
from email.message import EmailMessage

from app.core.config import settings

logger = logging.getLogger("app.email")


def _send_email_sync(
    recipient: str,
    subject: str,
    body: str,
) -> None:
    """
    Build and send an email using SMTP.

    This is a synchronous function because Python's
    built-in smtplib library is synchronous.
    """

    message = EmailMessage()

    # Who is sending the email?
    message["From"] = settings.mail_from

    # Who receives it?
    message["To"] = recipient

    # Email subject
    message["Subject"] = subject

    # Actual email content
    message.set_content(body)

    # Connect to the SMTP server (Mailpit locally)
    try:
        with smtplib.SMTP(
            settings.smtp_host,
            settings.smtp_port,
            timeout=3,
        ) as smtp:
            # Authenticate only if credentials are configured
            if settings.smtp_user and settings.smtp_password:
                smtp.login(
                    settings.smtp_user,
                    settings.smtp_password,
                )

            smtp.send_message(message)
    except (OSError, smtplib.SMTPException) as exc:
        logger.warning(
            "Could not connect to SMTP server at %s:%s (%s); email not delivered.",
            settings.smtp_host,
            settings.smtp_port,
            exc,
        )
        logger.debug(
            "Dev email fallback metadata recipient=%s subject=%s",
            recipient,
            subject,
        )


async def send_email(
    recipient: str,
    subject: str,
    body: str,
) -> None:
    """
    Asynchronous wrapper around the synchronous SMTP function.

    asyncio.to_thread() runs the blocking SMTP operation
    in a separate thread so it doesn't block FastAPI's
    asynchronous event loop.
    """

    await asyncio.to_thread(
        _send_email_sync,
        recipient,
        subject,
        body,
    )
