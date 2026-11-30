"""Interactive hidden-input CLI login for the T-Bank mobile API.

All credentials (phone, SMS code, password, PIN) are read directly from the
attached TTY with echo disabled and never pass through command-line arguments,
shell history, environment variables, or an LLM context.
"""

from __future__ import annotations

import getpass
import re
import warnings


PHONE_RE = re.compile(r"^\+7\d{10}$")


def _secret(prompt: str) -> str:
    return getpass.getpass(prompt).strip()


def main() -> None:
    warnings.filterwarnings(
        "ignore",
        message=r"Field 'lifespan' has an incomplete definition.*",
    )
    from src import server as upstream
    from src.client import TbankApiError

    phone = _secret("Телефон (+7XXXXXXXXXX, ввод скрыт): ")
    if not PHONE_RE.fullmatch(phone):
        raise SystemExit("Телефон должен быть в формате +7XXXXXXXXXX.")

    session = upstream._blank_session()
    print("Отправляю SMS через мобильный API Т-Банка…")
    hint = session.login(phone)
    phone = ""
    print(hint)

    stage = "otp"
    for _attempt in range(4):
        if stage == "otp":
            value = _secret("Код из SMS (ввод скрыт): ")
        elif stage == "password":
            value = _secret("Пароль аккаунта (ввод скрыт): ")
        elif stage == "pin":
            value = _secret("PIN приложения (ввод скрыт): ")
        else:
            raise SystemExit(f"Т-Банк запросил неподдерживаемый шаг: {stage}")
        try:
            session.confirm_step(stage, value)
            value = ""
            if session.access_token and session.mobile_sessionid:
                upstream._session = session
                if not upstream._save_session(session):
                    raise SystemExit("Вход выполнен, но сессию не удалось сохранить.")
                print(f"Вход завершён. Сессия сохранена: {upstream._SESSION_FILE}")
                return
        except TbankApiError as error:
            value = ""
            message = str(error.message or "").lower()
            if "password" in message or "парол" in message:
                stage = "password"
                continue
            if "pin" in message:
                stage = "pin"
                continue
            if "otp" in message or "sms" in message or "код" in message:
                stage = "otp"
                continue
            raise SystemExit("Т-Банк отклонил вход. Повтори попытку позже.") from None
    raise SystemExit("Слишком много шагов входа. Сессия не сохранена.")


if __name__ == "__main__":
    main()
