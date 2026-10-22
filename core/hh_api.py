"""Тонкий клиент официального HH API (OAuth) — замена Playwright для Части 2.

Путь Б из разбора доноров (docs/donors-analysis.md): своё OAuth-приложение HH
(регистрируется на https://dev.hh.ru/admin), стандартный браузерный OAuth.
Авторизация один раз (`python -m part_hh.hh_auth`), токен в data/hh_token.json
(gitignored), авто-refresh по истечении.

Почему API, а не браузер: убирает капчу/403/лок профиля Chrome, легче и быстрее,
работает на VPS 24/7. Заголовки X-Force-App-Access/X-HH-App-Active + десктопный
User-Agent — из разбора донора (именно их не хватало, когда мы ловили 403).

Эндпоинты: GET /vacancies, GET /resumes/mine, POST /negotiations (отклик),
POST /resumes/{id}/publish (поднятие резюме), GET /negotiations, DELETE
/negotiations/active/{id}.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import requests

HH_API_URL = "https://api.hh.ru"
HH_AUTHORIZE_URL = "https://hh.ru/oauth/authorize"
HH_TOKEN_URL = "https://hh.ru/oauth/token"

# Десктопный UA + заголовки «живого приложения» — из разбора донора (снимают 403/404).
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
)
MIN_DELAY = 0.345           # пауза между запросами (анти-DDOS-guard у HH)
_log = logging.getLogger("jobbot")


class HHApiError(RuntimeError):
    def __init__(self, status: int, detail: str = ""):
        super().__init__(f"HH API {status}: {detail}")
        self.status = status
        self.detail = detail


class HHApi:
    def __init__(self, client_id: str, client_secret: str, redirect_uri: str,
                 token_path: str | Path, user_agent: str | None = None):
        self.client_id = client_id
        self.client_secret = client_secret
        self.redirect_uri = redirect_uri
        self.token_path = Path(token_path)
        self.user_agent = user_agent or DEFAULT_USER_AGENT
        self.session = requests.Session()
        self._lock = threading.Lock()
        self._last_req = 0.0
        self.access_token = ""
        self.refresh_token = ""
        self.expires_at = 0
        self._load_token()

    # ---------------- OAuth ----------------
    def authorize_url(self, state: str = "jobbot") -> str:
        q = urlencode({
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "state": state,
        })
        return f"{HH_AUTHORIZE_URL}?{q}"

    @staticmethod
    def extract_code(code_or_url: str) -> str:
        """Принимает либо сам code, либо весь redirect-URL с ?code=..."""
        s = code_or_url.strip()
        if "code=" in s:
            qs = parse_qs(urlsplit(s).query)
            if qs.get("code"):
                return qs["code"][0]
        return s

    def exchange_code(self, code: str) -> None:
        self._token_request({
            "grant_type": "authorization_code",
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "redirect_uri": self.redirect_uri,
            "code": self.extract_code(code),
        })

    def _refresh(self) -> None:
        if not self.refresh_token:
            raise HHApiError(401, "нет refresh_token — нужна повторная авторизация")
        self._token_request({
            "grant_type": "refresh_token",
            "refresh_token": self.refresh_token,
        })

    def _token_request(self, data: dict[str, str]) -> None:
        r = self.session.post(HH_TOKEN_URL, data=data,
                              headers={"User-Agent": self.user_agent})
        if r.status_code != 200:
            raise HHApiError(r.status_code, (r.text or "")[:300])
        tok = r.json()
        self.access_token = tok["access_token"]
        self.refresh_token = tok.get("refresh_token", self.refresh_token)
        self.expires_at = int(time.time()) + int(tok.get("expires_in", 0))
        self._save_token()

    # ---------------- хранение токена ----------------
    def _save_token(self) -> None:
        self.token_path.parent.mkdir(parents=True, exist_ok=True)
        self.token_path.write_text(json.dumps({
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "expires_at": self.expires_at,
        }), encoding="utf-8")

    def _load_token(self) -> None:
        if not self.token_path.exists():
            return
        try:
            tok = json.loads(self.token_path.read_text(encoding="utf-8"))
            self.access_token = tok.get("access_token", "")
            self.refresh_token = tok.get("refresh_token", "")
            self.expires_at = int(tok.get("expires_at", 0))
        except Exception:
            _log.exception("[hh_api] не удалось прочитать токен")

    @property
    def authorized(self) -> bool:
        return bool(self.access_token or self.refresh_token)

    # ---------------- низкоуровневый запрос ----------------
    def _headers(self, auth: bool = True) -> dict[str, str]:
        h = {
            "User-Agent": self.user_agent,
            "Accept": "application/json",
            "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
            "X-Force-App-Access": "true",
            "X-HH-App-Active": "true",
        }
        if auth and self.access_token:
            h["Authorization"] = f"Bearer {self.access_token}"
        return h

    def _throttle(self) -> None:
        wait = MIN_DELAY - (time.monotonic() - self._last_req)
        if wait > 0:
            time.sleep(wait)

    def request(self, method: str, endpoint: str, *, params: dict | None = None,
                data: dict | None = None, _retry: bool = True) -> Any:
        method = method.upper()
        # авто-refresh до запроса, если токен протух
        if self.refresh_token and self.expires_at and time.time() >= self.expires_at - 60:
            try:
                self._refresh()
            except HHApiError:
                _log.warning("[hh_api] refresh не удался — пробуем как есть")

        url = HH_API_URL + "/" + endpoint.lstrip("/")
        with self._lock:
            self._throttle()
            try:
                r = self.session.request(
                    method, url, headers=self._headers(),
                    params=params if method == "GET" else None,
                    data=data if method in ("POST", "PUT") else None,
                    allow_redirects=False, timeout=30,
                )
            finally:
                self._last_req = time.monotonic()

        if r.status_code == 403 and _retry and self.refresh_token:
            # возможно протух токен — один раз рефрешим и повторяем
            try:
                self._refresh()
                return self.request(method, endpoint, params=params, data=data,
                                    _retry=False)
            except HHApiError:
                pass
        if r.status_code >= 400:
            raise HHApiError(r.status_code, (r.text or "")[:300])
        try:
            return r.json() if r.text else {}
        except ValueError:
            return {}

    # ---------------- публичное API ----------------
    def search_vacancies(self, params: dict) -> dict:
        """GET /vacancies. params: text/area/professional_role/schedule/period/page/per_page…"""
        return self.request("GET", "/vacancies", params=params)

    def vacancy(self, vacancy_id: str) -> dict:
        return self.request("GET", f"/vacancies/{vacancy_id}")

    def resumes_mine(self) -> dict:
        return self.request("GET", "/resumes/mine")

    def apply(self, resume_id: str, vacancy_id: str, message: str = "") -> Any:
        """POST /negotiations — отклик резюме на вакансию с сопроводительным."""
        return self.request("POST", "/negotiations", data={
            "resume_id": resume_id, "vacancy_id": vacancy_id, "message": message,
        })

    def resume_publish(self, resume_id: str) -> Any:
        """POST /resumes/{id}/publish — поднятие резюме (буст видимости)."""
        return self.request("POST", f"/resumes/{resume_id}/publish")

    def negotiations(self, params: dict | None = None) -> dict:
        return self.request("GET", "/negotiations", params=params or {})

    def withdraw(self, negotiation_id: str) -> Any:
        return self.request("DELETE", f"/negotiations/active/{negotiation_id}")
