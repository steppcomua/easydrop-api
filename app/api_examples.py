"""Test payloads displayed in the order endpoint's OpenAPI reference."""

recipient = {"given_name": "Тест", "family_name": "Перевірка", "phone": "380000000000"}
location = recipient | {"settlement_ref": "e718a680-4b33-11e4-ab6d-005056801329"}
example_line = {
    "model_id": "demo-model",
    "size": "39",
    "quantity": 1,
    "sale_total_minor": 260000,
    "candidates": [{
        "supplier_id": 18225, "supplier_name": "General_stores", "priority": 1,
        "article": "NK1005", "product_id": 229557, "size_id": 1604136, "size_label": "39",
    }],
}
demo = {
    "dry_run": True,
    "lines": [example_line],
    "preview_stock": [{"supplier_id": 18225, "product_id": 229557, "size_id": 1604136, "quantity": 2}],
}
cod = {"method": "cod", "total_minor": 260000, "prepaid_minor": 30000}
prepaid = {"method": "prepaid", "total_minor": 260000, "prepaid_minor": 260000}

ORDER_EXAMPLES = {
    "branch_cod": {
        "summary": "Отделение · наложенный платёж",
        "description": "Покупатель уже внёс 300 грн. Остаток к оплате при получении 2 300 грн. UUID отделения демонстрационный.",
        "value": demo | {
            "external_order_id": "demo-branch-001",
            "delivery": location | {"type": "branch", "warehouse_ref": "11111111-1111-4111-8111-111111111111"},
            "payment": cod,
        },
    },
    "locker_prepaid": {
        "summary": "Поштомат · предоплата",
        "description": "Заказ оплачен полностью. UUID поштомата демонстрационный.",
        "value": demo | {
            "external_order_id": "demo-locker-001",
            "delivery": location | {"type": "locker", "warehouse_ref": "22222222-2222-4222-8222-222222222222"},
            "payment": prepaid,
        },
    },
    "address_cod": {
        "summary": "На адрес · наложенный платёж",
        "description": "UUID улицы и данные получателя демонстрационные.",
        "value": demo | {
            "external_order_id": "demo-address-001",
            "delivery": location | {
                "type": "address", "patronymic": "Тестович",
                "street_ref": "33333333-3333-4333-8333-333333333333",
                "house": "12А", "private_house": False, "apartment": "34",
            },
            "payment": cod,
        },
    },
    "browser_checkout_preview": {
        "summary": "Поштомат · проверка оформления в браузере",
        "description": "Воркер проверит актуальный остаток, заполнит форму и остановится перед подтверждением.",
        "value": {
            "external_order_id": "demo-browser-001", "dry_run": True, "checkout_preview": True,
            "lines": [example_line],
            "delivery": location | {
                "type": "locker", "settlement_hint": "Київ", "warehouse_hint": "1001",
                "warehouse_ref": "8e00619f-76b4-11eb-ac16-b8830365bd14",
            },
            "payment": prepaid,
        },
    },
}
