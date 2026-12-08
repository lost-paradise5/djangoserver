import json
import logging

from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import render
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import (
    require_GET,
    require_POST,
)

from frostapp.models import Store
from frostapp.services.ukm4_cashiers import (
    CashierError,
    block_cashiers,
    list_cashiers,
)
from frostapp.services.ukm_rotation_bitrix_auth import (
    ukm_rotation_bitrix_required,
)


logger = logging.getLogger("ukm_logger")


@never_cache
@ukm_rotation_bitrix_required
@require_GET
def ukm4_cashiers_page(request):
    stores = list(
        Store.objects
        .exclude(ukm4store__isnull=True)
        .filter(ukm4store__gt=0)
        .order_by("ukm4store", "id")
        .values(
            "ukm4store",
            "name",
            "address",
        )
    )

    unique = {
        row["ukm4store"]: row
        for row in reversed(stores)
    }

    return render(
        request,
        "frostapp/ukm4_cashiers.html",
        {
            "stores": [
                unique[key]
                for key in sorted(unique)
            ],
            "bitrix_identity": (
                request.ukm_rotation_identity
            ),
        },
    )


def positive_int(value):
    number = int(value)

    if number <= 0:
        raise ValueError

    return number


@never_cache
@ukm_rotation_bitrix_required
@require_GET
def ukm4_cashiers_data(request):
    try:
        store_id = positive_int(
            request.GET.get("store_id")
        )

    except (ValueError, TypeError):
        return JsonResponse(
            {"error": "Выберите магазин."},
            status=400,
        )

    try:
        return JsonResponse(
            list_cashiers(store_id)
        )

    except CashierError as exc:
        return JsonResponse(
            {"error": str(exc)},
            status=409,
        )

    except Exception as exc:
        logger.error(
            "[UKM4/CASHIERS] read "
            "store=%s type=%s",
            store_id,
            type(exc).__name__,
        )

        return JsonResponse(
            {
                "error": (
                    "Не удалось прочитать базу магазина. "
                    "Повторите позже."
                ),
            },
            status=503,
        )


@transaction.non_atomic_requests
@never_cache
@ukm_rotation_bitrix_required
@require_POST
@csrf_protect
def ukm4_cashiers_block(request):
    try:
        body = json.loads(request.body)

        if (
            not isinstance(body, dict)
            or not isinstance(
                body.get("cashier_ids"),
                list,
            )
        ):
            raise ValueError

        store_id = positive_int(
            body.get("store_id")
        )

        if not (
            1 <= len(body["cashier_ids"]) <= 100
        ):
            raise ValueError

        ids = [
            positive_int(value)
            for value in body["cashier_ids"]
        ]

    except (ValueError, TypeError):
        return JsonResponse(
            {
                "error": (
                    "Выберите магазин и "
                    "от 1 до 100 сотрудников."
                ),
            },
            status=400,
        )

    try:
        result = block_cashiers(
            store_id,
            ids,
            request.ukm_rotation_identity,
        )

        return JsonResponse(result)

    except CashierError as exc:
        return JsonResponse(
            {"error": str(exc)},
            status=409,
        )

    except Exception as exc:
        logger.error(
            "[UKM4/CASHIERS] block "
            "store=%s type=%s",
            store_id,
            type(exc).__name__,
        )

        return JsonResponse(
            {
                "error": (
                    "Результат операции не подтверждён. "
                    "Обновите список перед повтором."
                ),
            },
            status=503,
        )
