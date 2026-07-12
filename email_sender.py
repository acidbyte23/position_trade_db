from __future__ import annotations

import html
import os
import smtplib
import ssl
import traceback
from dataclasses import dataclass
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class EmailConfig:
    mode: str
    host: str
    port: int
    username: str
    password: str
    sender: str
    use_ssl: bool
    starttls: bool
    dev_log_path: Path
    delivery_log_path: Path

    @classmethod
    def from_environment(cls) -> "EmailConfig":
        requested_mode = os.getenv(
            "EMAIL_MODE",
            "auto",
        ).strip().lower()
        if requested_mode not in {"auto", "console", "smtp"}:
            raise ValueError(
                "EMAIL_MODE must be 'auto', 'console', or 'smtp'."
            )

        host = os.getenv("SMTP_HOST", "").strip()
        sender = os.getenv(
            "SMTP_FROM",
            "Position Control <no-reply@example.com>",
        ).strip()
        has_real_host = bool(
            host
            and host.lower() not in {
                "smtp.example.com",
                "example.com",
            }
        )
        effective_mode = (
            "smtp"
            if requested_mode == "smtp"
            or (requested_mode == "auto" and has_real_host)
            else "console"
        )

        use_ssl = _env_bool("SMTP_USE_SSL", False)
        starttls = _env_bool("SMTP_STARTTLS", True)
        if use_ssl and starttls:
            raise ValueError(
                "SMTP_USE_SSL and SMTP_STARTTLS cannot both be true."
            )

        return cls(
            mode=effective_mode,
            host=host,
            port=int(
                os.getenv(
                    "SMTP_PORT",
                    "465" if use_ssl else "587",
                )
            ),
            username=os.getenv("SMTP_USERNAME", "").strip(),
            password=os.getenv("SMTP_PASSWORD", ""),
            sender=sender,
            use_ssl=use_ssl,
            starttls=starttls,
            dev_log_path=Path(
                os.getenv(
                    "MAGIC_LINK_DEV_LOG",
                    "data/dev_magic_links.log",
                )
            ),
            delivery_log_path=Path(
                os.getenv(
                    "EMAIL_DELIVERY_LOG",
                    "data/email_delivery.log",
                )
            ),
        )

    def validate_smtp(self) -> None:
        if self.mode != "smtp":
            return
        if not self.host:
            raise RuntimeError(
                "SMTP mode is active but SMTP_HOST is empty."
            )
        if not self.sender or "example.com" in self.sender.lower():
            raise RuntimeError(
                "SMTP_FROM must contain a real sender address."
            )
        if self.username and not self.password:
            raise RuntimeError(
                "SMTP_USERNAME is configured but SMTP_PASSWORD is empty."
            )

    @property
    def description(self) -> str:
        if self.mode == "smtp":
            security = (
                "SSL"
                if self.use_ssl
                else "STARTTLS"
                if self.starttls
                else "plain SMTP"
            )
            return (
                f"SMTP delivery via {self.host}:{self.port} "
                f"({security})"
            )
        return (
            "Console development mode; no external email is sent"
        )


@dataclass(frozen=True)
class EmailDeliveryResult:
    mode: str
    recipient: str
    detail: str


class MagicLinkEmailSender:
    def __init__(self, config: EmailConfig | None = None) -> None:
        self.config = config or EmailConfig.from_environment()

    def _log(
        self,
        *,
        status: str,
        recipient: str,
        detail: str,
    ) -> None:
        self.config.delivery_log_path.parent.mkdir(
            parents=True,
            exist_ok=True,
        )
        timestamp = datetime.now(timezone.utc).isoformat(
            timespec="seconds"
        )
        with self.config.delivery_log_path.open(
            "a",
            encoding="utf-8",
        ) as file:
            file.write(
                f"{timestamp}\t{status}\t{recipient}\t{detail}\n"
            )

    def send_magic_link(
        self,
        *,
        recipient: str,
        link: str,
        expires_minutes: int,
    ) -> EmailDeliveryResult:
        if self.config.mode == "console":
            self.config.dev_log_path.parent.mkdir(
                parents=True,
                exist_ok=True,
            )
            with self.config.dev_log_path.open(
                "a",
                encoding="utf-8",
            ) as file:
                file.write(f"{recipient}\t{link}\n")
            print(
                f"MAGIC LOGIN LINK for {recipient}: {link}",
                flush=True,
            )
            self._log(
                status="CONSOLE",
                recipient=recipient,
                detail=link,
            )
            return EmailDeliveryResult(
                mode="console",
                recipient=recipient,
                detail=str(self.config.dev_log_path),
            )

        self.config.validate_smtp()
        message = EmailMessage()
        message["Subject"] = "Your Position Control login link"
        message["From"] = self.config.sender
        message["To"] = recipient
        message.set_content(
            "Use this one-time link to sign in to Position Control:\n\n"
            f"{link}\n\n"
            f"The link expires in {expires_minutes} minutes and "
            "can only be used once."
        )
        safe_link = html.escape(link, quote=True)
        message.add_alternative(
            f"""
            <html><body style="font-family:Arial,sans-serif;
            background:#07110b;color:#e7fff0;padding:24px">
              <div style="max-width:560px;margin:auto;background:#0d1b12;
              border:1px solid #173c27;border-radius:14px;padding:28px">
                <h2 style="color:#00e676">Position Control</h2>
                <p>Use the button below to sign in.</p>
                <p style="margin:28px 0">
                  <a href="{safe_link}" style="background:#00e676;
                  color:#07110b;text-decoration:none;padding:12px 18px;
                  border-radius:8px;font-weight:bold">Sign in</a>
                </p>
                <p>This one-time link expires in
                {expires_minutes} minutes.</p>
                <p style="font-size:12px;color:#8ba394">
                If you did not request this link, ignore this email.</p>
              </div>
            </body></html>
            """,
            subtype="html",
        )

        context = ssl.create_default_context()
        try:
            if self.config.use_ssl:
                with smtplib.SMTP_SSL(
                    self.config.host,
                    self.config.port,
                    context=context,
                    timeout=25,
                ) as server:
                    server.ehlo()
                    if self.config.username:
                        server.login(
                            self.config.username,
                            self.config.password,
                        )
                    refused = server.send_message(message)
            else:
                with smtplib.SMTP(
                    self.config.host,
                    self.config.port,
                    timeout=25,
                ) as server:
                    server.ehlo()
                    if self.config.starttls:
                        server.starttls(context=context)
                        server.ehlo()
                    if self.config.username:
                        server.login(
                            self.config.username,
                            self.config.password,
                        )
                    refused = server.send_message(message)

            if refused:
                raise RuntimeError(
                    "SMTP server refused recipients: "
                    + ", ".join(refused)
                )

            detail = f"{self.config.host}:{self.config.port}"
            self._log(
                status="SENT",
                recipient=recipient,
                detail=detail,
            )
            return EmailDeliveryResult(
                mode="smtp",
                recipient=recipient,
                detail=detail,
            )
        except Exception as exc:
            self._log(
                status="FAILED",
                recipient=recipient,
                detail=f"{type(exc).__name__}: {exc}",
            )
            print(traceback.format_exc(), flush=True)
            raise

    def test_connection(self) -> str:
        self.config.validate_smtp()
        if self.config.mode != "smtp":
            return self.config.description

        context = ssl.create_default_context()
        if self.config.use_ssl:
            with smtplib.SMTP_SSL(
                self.config.host,
                self.config.port,
                context=context,
                timeout=25,
            ) as server:
                server.ehlo()
                if self.config.username:
                    server.login(
                        self.config.username,
                        self.config.password,
                    )
        else:
            with smtplib.SMTP(
                self.config.host,
                self.config.port,
                timeout=25,
            ) as server:
                server.ehlo()
                if self.config.starttls:
                    server.starttls(context=context)
                    server.ehlo()
                if self.config.username:
                    server.login(
                        self.config.username,
                        self.config.password,
                    )
        return self.config.description
