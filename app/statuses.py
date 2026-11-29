from __future__ import annotations

from enum import IntEnum, StrEnum


class CRMState(StrEnum):
    NEW = "new"
    ACCEPTED = "accepted"
    RETURNED = "returned"
    DECLINED = "declined"
    CANCELLED = "cancelled"


CRM_STATE_LABELS = {
    CRMState.NEW: "Нові",
    CRMState.ACCEPTED: "Прийняті",
    CRMState.RETURNED: "Повернення",
    CRMState.DECLINED: "Відхилені",
    CRMState.CANCELLED: "Отменён",
}


class CRMDeliveryCode(IntEnum):
    """Numeric values in the EasyDrop tracking-status filter."""

    AWAITING_SHIPMENT = 1, "Чекає на надходження"
    DELETED = 2, "Видалено"
    NOT_FOUND = 3, "Не знайдено"
    IN_DESTINATION_CITY = 4, "Відправлення у місті"
    IN_TRANSIT = 5, "Відправлення слідує"
    AT_PICKUP_POINT = 6, "На пошті"
    RECEIVED = 7, "Отримано"
    UNDER_INSPECTION = 8, "На огляді"
    REFUSED = 10, "Відмова"
    ADDRESS_CHANGED = 11, "Адресу змінено"
    STORAGE_ENDED = 12, "Припинено зберігання"
    OUT_FOR_DELIVERY = 13, "На шляху до отримувача"
    DELIVERY_FAILED = 14, "Доставка не вдалась"
    RESCHEDULED = 15, "Дату доставки змінено"
    PACKING = 16, "Комплектується"
    SELF_PICKUP = 17, "Самовивіз"
    DECLINED = 18, "Відхилений"
    DESTROYED = 19, "Знищено внаслідок ворожої атаки"

    def __new__(cls, code: int, label: str):
        member = int.__new__(cls, code)
        member._value_ = code
        member.label = label
        return member

    @property
    def status(self) -> DeliveryStatus:
        return DeliveryStatus[self.name]


DeliveryStatus = StrEnum("DeliveryStatus", [*(code.name for code in CRMDeliveryCode), "UNKNOWN"])
_CODE_BY_LABEL = {code.label.casefold(): code for code in CRMDeliveryCode}


def normalize_delivery_status(label: str | None) -> DeliveryStatus | None:
    normalized = " ".join((label or "").split()).casefold()
    if not normalized:
        return None
    code = _CODE_BY_LABEL.get(normalized)
    return code.status if code is not None else DeliveryStatus.UNKNOWN


def crm_delivery_code(status: str | None) -> CRMDeliveryCode | None:
    return CRMDeliveryCode.__members__.get(status.upper()) if status else None
