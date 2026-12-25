import re
from datetime import date, time
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import AwareDatetime, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from zakaz.telematics_schedule import DIGEST_TIME


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="ZAKAZ_", env_file=".env", extra="ignore", hide_input_in_errors=True,
    )

    database_url: str = "sqlite+aiosqlite:///data/zakaz.db"
    storage_dir: Path = Path("data/files")
    catalog_path: Path = Path("data/catalog.json")
    history_path: Path = Path("data/history.json")
    # Table "wording -> 1C work"; empty means the copy inside the package (zakaz/work_rules.csv).
    work_rules_path: Path | None = None
    order_vin_register_path: Path | None = None
    order_vehicle_check_path: Path | None = None
    one_c_fleet_probe_dir: Path | None = None
    one_c_aux_export_dir: Path | None = None
    one_c_catalog_import_once_dir: Path | None = None
    one_c_register_import_once_dir: Path | None = None
    # Opt in per installation. The local read-only probe does not need this switch.
    one_c_fleet_excel_enabled: bool = False
    one_c_pick_catalogs_enabled: bool = False
    contract_check_pilot_dir: Path | None = None
    drivematics_database: Path | None = None
    telematics_start_date: date | None = None
    engine_due_chat_id: int | None = Field(default=None, ge=-(2**63), lt=2**63)
    engine_due_group_enabled: bool = False
    engine_due_gearbox_enabled: bool = False
    engine_due_hour_msk: int | None = Field(default=None, ge=0, le=23)
    engine_due_minute_msk: int | None = Field(default=None, ge=0, le=59)
    bot_token: SecretStr | None = None
    bot_username: str | None = None
    test_mode: bool = False
    admin_id: int | None = None
    login_contact_id: int | None = None
    initial_worker_ids: str = ""
    ocr_provider: Literal["disabled", "gemini", "openai"] = "disabled"
    ocr_timeout_seconds: int = 60
    ocr_concurrency: int = 1
    gemini_api_key: SecretStr | None = None
    gemini_model: str = "gemini-3.5-flash"
    openai_api_key: SecretStr | None = None
    openai_model: str = "gpt-5.4-mini"
    # The model's hint for a work line that goes to a question (text only, no photos). On by default;
    # it works only when the OpenAI key is set. The model defaults to openai_model.
    work_suggest_enabled: bool = True
    work_suggest_model: str | None = None
    work_suggest_timeout_seconds: int = 20
    max_image_bytes: int = 20 * 1024 * 1024
    one_c_write_enabled: bool = False
    one_c_read_enabled: bool = False
    one_c_fleet_sync_resume_at: AwareDatetime | None = None
    one_c_fill_preview_enabled: bool = False
    # Optional automatic submission after all questions are resolved.
    auto_submit: bool = False
    # Quiet seconds after the last upload before recognition starts by itself; 0 keeps the start button.
    auto_start_seconds: float = Field(default=5, ge=0, le=300)
    one_c_profile_dir: Path = Path(".private/chrome")
    one_c_helpers_dir: Path = Path(".")
    one_c_url: str = ""
    google_sheets_id: str | None = None
    google_sheets_credentials: Path | None = None
    stels_base_url: str = "https://telematics.example.invalid/api"
    stels_username: SecretStr | None = None
    stels_password: SecretStr | None = None

    @field_validator("stels_base_url")
    @classmethod
    def stels_https(cls, value: str) -> str:
        address = urlsplit(value)
        if (address.scheme != "https" or not address.hostname or address.username is not None
                or address.password is not None or address.query or address.fragment):
            raise ValueError("Укажите HTTPS-адрес API STELS без учётных данных и параметров")
        return value.rstrip("/")

    @field_validator("work_rules_path", mode="before")
    @classmethod
    def readable_work_rules(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        if isinstance(value, str | Path):
            from zakaz.work_rules import load_work_rules

            load_work_rules(Path(value))  # a typo in the table stops the start with a clear message
        return value

    @field_validator("ocr_provider", mode="before")
    @classmethod
    def legacy_local_ocr(cls, value: object) -> object:
        # Old local-only installations never opted into sending photos to Google.
        return "disabled" if value == "local" else value

    @field_validator("google_sheets_id")
    @classmethod
    def valid_google_sheets_id(cls, value: str | None) -> str | None:
        if not value:
            return None
        if not re.fullmatch(r"[A-Za-z0-9_-]{20,128}", value):
            raise ValueError("Укажите ID Google-таблицы между /d/ и /edit")
        return value

    @field_validator("gemini_model")
    @classmethod
    def valid_gemini_model(cls, value: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", value):
            raise ValueError("Укажите имя модели Gemini без URL и префикса models/")
        return value

    @field_validator("admin_id", "login_contact_id")
    @classmethod
    def positive_id(cls, value: int | None) -> int | None:
        if value is not None and value <= 0:
            raise ValueError("Telegram ID должен быть положительным")
        return value

    @field_validator("work_suggest_model", mode="before")
    @classmethod
    def valid_work_suggest_model(cls, value: object) -> object:
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", value.strip()):
            raise ValueError("Укажите имя модели OpenAI без URL")
        return value.strip()

    @field_validator("ocr_concurrency", "ocr_timeout_seconds", "work_suggest_timeout_seconds", "max_image_bytes")
    @classmethod
    def positive(cls, value: int) -> int:
        if value <= 0:
            raise ValueError("Значение должно быть положительным")
        return value

    @property
    def worker_ids(self) -> list[int]:
        return [int(value.strip()) for value in self.initial_worker_ids.split(",") if value.strip()]

    @property
    def engine_due_time_msk(self) -> time:
        hour = self.engine_due_hour_msk
        minute = self.engine_due_minute_msk
        if minute is None:
            minute = DIGEST_TIME.minute if hour is None else 0
        return time(DIGEST_TIME.hour if hour is None else hour, minute)

    @model_validator(mode="after")
    def safe_prototype(self) -> "Settings":
        if self.engine_due_chat_id == 0:
            raise ValueError("Укажите Telegram ID получателя сводки ТО ДВС")
        if self.engine_due_chat_id is not None and self.engine_due_chat_id < 0 and not self.engine_due_group_enabled:
            raise ValueError("Для отправки ТО ДВС в группу явно включите ZAKAZ_ENGINE_DUE_GROUP_ENABLED")
        if (self.google_sheets_id is None) != (self.google_sheets_credentials is None):
            raise ValueError("Для выгрузки в Google укажите и ID таблицы, и путь к JSON учётной записи")
        if self.google_sheets_id and not self.one_c_read_enabled:
            raise ValueError("Для выгрузки в Google включите сверку с 1С")
        if self.one_c_pick_catalogs_enabled and not self.one_c_read_enabled:
            raise ValueError("Для обновления справочников подбора включите чтение 1С")
        if self.one_c_aux_export_dir is not None and not self.one_c_read_enabled:
            raise ValueError("Для запросов журналов Beta и Gamma требуется общее чтение 1С.")
        if self.one_c_catalog_import_once_dir and not self.one_c_pick_catalogs_enabled:
            raise ValueError("Для разового импорта включите справочники подбора 1С")
        if self.one_c_register_import_once_dir and not self.one_c_read_enabled:
            raise ValueError("Для разового импорта журнала включите чтение 1С")
        if self.one_c_register_import_once_dir and self.one_c_catalog_import_once_dir:
            raise ValueError("Нельзя одновременно включить разовый импорт журнала и справочников 1С")
        if self.one_c_write_enabled and not (self.one_c_read_enabled and self.one_c_fill_preview_enabled):
            raise ValueError("Для тестовой записи в 1С включите чтение и заполнение форм")
        ids = self.worker_ids
        if any(value <= 0 for value in ids):
            raise ValueError("Telegram ID должен быть положительным")
        if self.admin_id in ids:
            raise ValueError("Роли администратора и рабочего пользователя не совмещаются")
        return self
