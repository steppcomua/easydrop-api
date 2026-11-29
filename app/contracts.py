from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from scripts.allocation import Order, StockKey, parse_order
from .statuses import CRMDeliveryCode, CRMState, DeliveryStatus


Slug = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9-]{0,63}$")]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
Positive = Annotated[int, Field(strict=True, gt=0)]
NonNegative = Annotated[int, Field(strict=True, ge=0)]
State = Literal[
    "queued", "processing", "preview_completed", "placed", "partially_placed", "needs_review",
    "partially_cancelled", "cancelled",
]
PartState = Literal["pending", "preview_completed", "submitting", "placed", "needs_review", "partially_cancelled", "cancelled"]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SourceKey(Contract):
    supplier_id: Positive
    product_id: Positive
    size_id: Positive

    @property
    def key(self) -> StockKey:
        return self.supplier_id, self.product_id, self.size_id


class SupplierCandidate(SourceKey):
    supplier_name: Text
    article: Text
    priority: Positive
    size_label: Text


class Line(Contract):
    model_id: Text
    size: Text
    quantity: Positive
    candidates: list[SupplierCandidate] = Field(min_length=1)
    sale_total_minor: NonNegative | None = Field(
        default=None, exclude_if=lambda amount: amount is None,
        description="Цена продажи всей строки после скидок, за указанное количество, в копейках.",
    )


class PreviewStock(SourceKey):
    quantity: NonNegative


class DeliveryRecipient(Contract):
    given_name: Text
    family_name: Text
    phone: Text


class ReferencedDelivery(DeliveryRecipient):
    settlement_ref: UUID = Field(description="UUID населённого пункта из справочника Новой почты (SettlementRef).")
    settlement_hint: Text | None = Field(default=None, exclude_if=lambda value: value is None,
                                         description="Название населённого пункта для поиска в форме CRM.")


class PickupDelivery(ReferencedDelivery):
    warehouse_ref: UUID = Field(description="UUID выбранного отделения или поштомата (Ref из справочника пунктов Новой почты).")
    warehouse_hint: Text | None = Field(default=None, exclude_if=lambda value: value is None,
                                        description="Номер или название пункта для поиска в форме CRM.")


class BranchDelivery(PickupDelivery):
    type: Literal["branch"]


class LockerDelivery(PickupDelivery):
    type: Literal["locker"]


class AddressDelivery(ReferencedDelivery):
    type: Literal["address"]
    patronymic: Text
    street_ref: UUID | None = Field(default=None, description="UUID выбранной улицы, если улица указана.")
    street_hint: Text | None = Field(default=None, exclude_if=lambda value: value is None,
                                     description="Название улицы для поиска в форме CRM.")
    house: Text = Field(description="Номер дома. Строка, например 12А.")
    private_house: bool = Field(default=False, description="Флаг «Приватний будинок». true для частного дома.")
    apartment: Text | None = Field(default=None, description="Номер квартиры, если указан.")


Delivery = Annotated[BranchDelivery | LockerDelivery | AddressDelivery, Field(discriminator="type")]


class Payment(Contract):
    method: Literal["cod", "prepaid"] = Field(description="cod — Накладений. prepaid — Передплата.")
    total_minor: NonNegative = Field(description="Сумма к оплате покупателем до вычета предоплаты, в копейках.")
    prepaid_minor: NonNegative = Field(default=0, description="Сумма, уже полученная от покупателя, в копейках.")
    currency: Literal["UAH"] = "UAH"


class OrderRequest(Contract):
    store_id: Slug | None = None
    crm_account_id: Slug | None = None
    external_order_id: Text
    dry_run: bool = Field(default=True, strict=True)
    checkout_preview: Literal[True] | None = Field(
        default=None, exclude_if=lambda value: value is None,
        description="При dry_run=true подготовить формы в браузере и остановиться перед подтверждением.",
    )
    lines: list[Line] = Field(min_length=1)
    preview_stock: list[PreviewStock] | None = Field(default=None, description="Synthetic inventory for an allocation preview.")
    delivery: Delivery | None = None
    payment: Payment | None = None

    @property
    def uses_browser(self) -> bool:
        return not self.dry_run or self.checkout_preview is True

    def to_draft(self, store_id: str, crm_account_id: str) -> Order:
        draft = parse_order({
            "store_id": store_id, "crm_account_id": crm_account_id,
            "external_order_id": self.external_order_id,
            "lines": [line.model_dump() for line in self.lines],
        })
        if self.preview_stock is not None:
            expected = {c.stock_key for line in draft.lines for c in line.candidates}
            provided = {row.key for row in self.preview_stock}
            if expected != provided or len(provided) != len(self.preview_stock):
                raise ValueError("Provide exactly one preview_stock row per supplier, product and size in the order.")
        if self.payment and self.payment.prepaid_minor > self.payment.total_minor:
            raise ValueError("Prepayment cannot exceed the order total.")
        sale_totals = [line.sale_total_minor for line in self.lines if line.sale_total_minor is not None]
        if sale_totals:
            if len(sale_totals) != len(self.lines):
                raise ValueError("Provide sale_total_minor for every line when passing sale prices.")
            if self.payment and self.payment.total_minor < sum(sale_totals):
                raise ValueError("The order total cannot be less than the sum of line sale prices.")
            if self.payment and self.payment.method == "prepaid" and self.payment.prepaid_minor != self.payment.total_minor:
                raise ValueError("A prepaid order with sale prices must be paid in full.")
        if self.uses_browser:
            if self.checkout_preview and not self.dry_run:
                raise ValueError("checkout_preview requires dry_run=true.")
            if self.preview_stock is not None:
                raise ValueError("Browser orders use live stock. Omit preview_stock.")
            if self.delivery is None or self.payment is None or not sale_totals:
                raise ValueError("Browser orders require typed delivery, payment and sale_total_minor for every line.")
        return draft


class PreviewItem(Contract):
    model_id: str
    size: str
    quantity: int
    article: str
    product_id: int
    size_id: int


class PreviewPart(Contract):
    supplier_id: int
    supplier_name: str
    items: list[PreviewItem]
    sale_total_minor: NonNegative | None = Field(
        default=None, exclude_if=lambda amount: amount is None,
        description="Цена продажи всех позиций этой части заказа в копейках.",
    )
    cod_minor: NonNegative | None = Field(
        default=None, exclude_if=lambda amount: amount is None,
        description="Сумма наложенного платежа для этой части в копейках.",
    )
    prepaid_minor: NonNegative | None = Field(default=None, exclude_if=lambda amount: amount is None)


class DeliveryStatusFields(Contract):
    delivery_status: DeliveryStatus | None = None
    delivery_status_code: CRMDeliveryCode | None = Field(
        default=None, description="Числовой код из фильтра «Статус ТТН» EasyDrop.", examples=[7],
    )
    delivery_status_raw: str | None = None


class CRMOrderRow(DeliveryStatusFields):
    crm_order_id: str
    model_name: str | None = None
    size: str | None = None
    quantity: Positive = 1
    crm_status: CRMState | None = None
    shipment_id: UUID | None = None


class Shipment(DeliveryStatusFields):
    id: UUID
    carrier: Literal["nova_poshta"] = "nova_poshta"
    tracking_number: Annotated[str, StringConstraints(pattern=r"^[0-9]{14}$")]


class FulfillmentPart(PreviewPart):
    id: UUID
    status: PartState
    crm_rows: list[CRMOrderRow] = Field(default_factory=list, description="Строки CRM этой части поставщика.")
    shipments: list[Shipment] = Field(default_factory=list, description="Посылки по полным ТТН. Строки связаны через shipment_id.")
    error_code: str | None = None


class WebhookOrder(Contract):
    id: UUID
    external_order_id: str
    version: Positive
    status: State
    dry_run: bool
    parts: list[FulfillmentPart]


class OrderUpdated(Contract):
    event_id: UUID
    type: Literal["order.updated"] = "order.updated"
    occurred_at: datetime
    store_id: Slug
    order: WebhookOrder


class PreviewResult(Contract):
    outcome: Literal["validated", "allocated", "insufficient_stock"]
    line_count: int
    unit_count: int
    parts: list[PreviewPart] = Field(default_factory=list)
    message: str | None = None


class AcceptedOrder(Contract):
    id: UUID
    external_order_id: str
    status: State
    queue_job_id: int
    dry_run: bool = True
    replayed: bool = False


class OrderStatus(Contract):
    id: UUID
    store_id: str
    crm_account_id: str
    external_order_id: str
    status: State
    queue_job_id: int
    request_id: UUID
    created_at: datetime
    updated_at: datetime
    dry_run: bool = True
    result: PreviewResult | None = None
    version: int | None = Field(default=None, exclude_if=lambda value: value is None)
    parts: list[FulfillmentPart] | None = Field(default=None, exclude_if=lambda value: value is None)


class ErrorResult(Contract):
    error: str
    message: str
    request_id: UUID
