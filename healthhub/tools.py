"""Инструменты MCP, которые видит приложение с чатом."""

import json
import time
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any, Literal
from zoneinfo import available_timezones

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from . import backup, balance, dishes, family, micronutrients, nutrition, totals
from .archive import Archives
from .auth import ARCHIVE_LINK_TTL, LINK_TTL, Auth
from .catalog import ARCHIVE_SNAPSHOTS, DETAILED, SNAPSHOTS
from .config import Config
from .db import Database, unpack
from .garmin import GarminError
from .google import GoogleError
from .sync import Sync

INSTRUCTIONS = """\
Health Hub ведёт дневник питания одного человека и считает баланс калорий. Данные часов Garmin подключаются \
по желанию: многие пользуются сервером без них, и это нормально.

Еда. Сервер не распознаёт блюда: это делаешь ты. По фото или описанию определи продукты и вес порций, \
посчитай калории, белки, жиры, углеводы, витамины и минералы. Если неясность сильно меняет итог \
(масло, соус, размер порции), задай один короткий вопрос. Покажи расчёт и вызови log_meal. \
Витамины и минералы оценивай по каждому продукту так же, как калории: по типичному составу из таблиц (например \
USDA) на съеденный вес, с учётом готовки, и сложи в nutrients. Старайся пройти весь список полей. Ноль ставь, только \
если вещества в еде действительно нет (B12 в овощах). Не можешь оценить — пропусти поле: пропуск значит «неизвестно». \
Сохраняй всё, что человек рассказал: точное время, meal_type, полный состав с весом, марку, способ приготовления, \
его слова в description. Чего не знаешь, не выдумывай и ради полноты не допрашивай. Что человек ел в какой-то день, \
смотри в get_food_diary.

Сохранённые блюда. Если человек называет блюдо, а не описывает его («съел рагу», «мой обычный завтрак»), сначала \
вызови find_dishes и записывай через log_dish: числа порции посчитает сервер. Не нашлось — попробуй find_meals. \
regular — постоянное блюдо с одним и тем же составом. batch — одна конкретная готовка с датой: вчерашнее рагу и рагу \
прошлой недели — разные записи с разным составом. Подошло несколько блюд или готовка старая — спроси, какое имеется \
в виду. Не подставляй похожее молча. \
Когда человек рассказывает, что приготовил, сохрани batch через save_dish: все продукты с весом, масло тоже, и вес \
готового блюда без посуды. Сырые веса вместо него не складывай: при готовке вода выкипает или впитывается. \
Не взвесил — сохрани без веса, порции запишешь долей. Сама готовка — ещё не еда: съеденное записывай через log_dish. \
Если в остаток что-то добавили, сохрани новую готовку: её продукты — это left прежней и добавка, а прежнюю отметь \
finished. Постоянное блюдо сохраняй, когда человек просит или соглашается.

Витамины и добавки. Чего хватает и чего не хватает, бери из get_nutrient_report, сам не складывай: nutrients в \
get_day_balance и дневнике — это только еда, без добавок. Судить лучше по неделе и больше, один день мало что значит. \
Называй low, а про not_enough_data говори, что данных мало, а не что вещества не хватает. По low предложи обычные \
продукты. Это оценка рациона, а не анализ: дефицит не диагностируй, дозы и новые добавки не назначай, с above_limit \
советуй сверить дозу с врачом. Витамин D из солнца сервер не видит. \
Добавку сохраняй один раз через save_supplement, состав бери с этикетки или фото на одну капсулу, таблетку или мерную \
ложку, единицы переводи сам (витамин D: 40 МЕ = 1 мкг). Не знаешь состава — попроси фото этикетки, не выдумывай. \
Приём записывай через log_supplements, когда человек сказал, что принял: сама по себе добавка не засчитывается. \
«Выпил все витамины» — это добавки с daily_amount. Протеин, гейнер и батончики — это еда, их записывай через log_meal.

Итоги. «Сколько всего», «в среднем», «за месяц, год или всё время», «сравни месяцы» — это get_totals: тренировки, \
калории, еда, шаги, сон, вес и остальное за период любой длины. Сам не складывай и длинный период на части не дели. \
Отдельные тренировки списком — get_activities.

Баланс. Числа об остатке, дефиците и избытке бери из get_day_balance, get_period_summary и get_totals, сам их не \
считай. Тренировки уже входят в активные калории дня, не прибавляй их отдельно. Если в ответе есть problem или \
garmin_updated_at давний, скажи об этом.

Без Garmin. Расход берётся из дневной нормы daily_burn_kcal. Если get_day_balance или log_meal сообщает, что норма \
не задана, предложи её посчитать: спроси пол, возраст, рост, вес и образ жизни, вызови estimate_daily_burn, покажи \
результат и после согласия сохрани через set_targets. Если человек хочет только записывать еду, норма не нужна. \
В норму уже входит обычная активность, тренировки к ней не прибавляй. Вес из чата записывай через log_weight. \
Подключать Garmin сам не предлагай, если человек сказал, что часов нет.

Детский профиль. Это аккаунт ребёнка, привязанный к родителю: в ответах есть child_profile. Норму калорий задаёт \
только родитель через set_child_norm. Сам её не считай и не подбирай: формула сервера только для взрослых, а сколько \
нужно ребёнку, лучше спросить у педиатра. Ребёнку показывай съеденное и остаток спокойно, без оценок; дефицит, \
похудение и пропуск еды не предлагай. Если родитель говорит о еде ребёнка, передай в child почту ребёнка, \
иначе запись попадёт в дневник родителя. Неясно, чья еда, — спроси.

Подключение. Ключ Garmin нельзя принимать в чате: вызови connect_garmin и дай человеку ссылку.
"""

READ = ToolAnnotations(read_only_hint=True, open_world_hint=False)
WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False)
REMOVE = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False)

Day = Annotated[date, Field(description="Дата ГГГГ-ММ-ДД")]
Child = Annotated[
    str | None,
    Field(description="Только для родителя: почта привязанного ребёнка, если речь о его еде. Пусто — сам человек"),
]
Source = Literal["photo", "description", "weighed", "label"]
Confidence = Literal["low", "medium", "high"]
MealType = Literal["breakfast", "lunch", "dinner", "snack"]
DishKind = Literal["regular", "batch"]
Kind = Literal[
    "summary", "sleep", "hrv", "weight", "stress", "steps", "hydration", "vo2max", "weight_goal", "wellness_activity",
    "fitness_age", "body_battery", "heart_rate", "hrv_detail", "spo2", "sleep_detail", "food_log", "menstrual_day",
    "menstrual_summary", "day_summary", "profile_settings", "heart_rate_zones", "activity_types",
    "stress_detail", "respiration", "body_battery_detail", "nutrition_daily", "hydration_log",
    "personal_records", "gear",
]  # fmt: skip
# Сколько дней отдавать за раз: подробные ряды объёмные. Остальное — до 92 дней.
KIND_DAYS = {"heart_rate": 3, "hrv_detail": 3, "body_battery": 7, "sleep_detail": 1, "spo2": 7, "food_log": 7,
             "menstrual_day": 31, "menstrual_summary": 31, "day_summary": 14, "stress_detail": 3,
             "respiration": 3, "body_battery_detail": 3}  # fmt: skip
SLEEP_FIELDS = (
    "sleepTimeSeconds", "napTimeSeconds", "deepSleepSeconds", "lightSleepSeconds", "remSleepSeconds",
    "awakeSleepSeconds", "sleepStartTimestampLocal", "sleepEndTimestampLocal", "averageRespirationValue",
    "lowestRespirationValue", "highestRespirationValue", "averageSpO2Value", "lowestSpO2Value",
    "avgSleepStress", "avgHeartRate", "awakeCount", "sleepScores",
)  # fmt: skip
ACTIVITY_FIELDS = (
    "activityId", "activityName", "startTimeLocal", "distance", "duration", "movingDuration", "calories",
    "bmrCalories", "averageHR", "maxHR", "averageSpeed", "elevationGain", "avgPower", "steps",
    "aerobicTrainingEffect", "anaerobicTrainingEffect", "vO2MaxValue",
)  # fmt: skip
Section = Literal[
    "activities", "calories", "food", "nutrients", "supplements", "steps", "sleep", "heart", "water", "weight",
    "fitness",
]  # fmt: skip
PARENT_CAN = "видит дневник, съеденное и остаток, может записать и исправить еду, задаёт норму"


def iso(moment: float | None) -> str | None:
    return datetime.fromtimestamp(moment, UTC).isoformat(timespec="minutes") if moment else None


def activity_table(activities: list[dict[str, Any]]) -> dict[str, Any]:
    """Тренировки таблицей: названия полей не повторяются в каждой строке, и год помещается в один ответ."""
    found = [{**a, "type": (a.get("activityType") or {}).get("typeKey")} for a in activities]
    columns = [c for c in ("type", *ACTIVITY_FIELDS) if any(a.get(c) is not None for a in found)]
    by_type: dict[str, dict[str, float]] = {}
    for a in found:
        total = by_type.setdefault(a["type"] or "unknown", {"count": 0, "distance": 0, "duration": 0, "calories": 0})
        total["count"] += 1
        for field in ("distance", "duration", "calories"):
            total[field] += a.get(field) or 0
    return {
        "count": len(found),
        "by_type": {t: {k: round(v) for k, v in total.items()} for t, total in by_type.items()},
        "columns": columns,
        "rows": [[round(v, 3) if isinstance(v := a.get(c), float) else v for c in columns] for a in found],
    }


def register(mcp: MCPServer, config: Config, db: Database, auth: Auth, sync: Sync, archives: Archives) -> None:
    def me() -> dict[str, Any]:
        token = get_access_token()
        user = db.user(token.subject) if token and token.subject else None
        if user is None:
            raise ToolError("Нужно войти заново")
        return user

    def person(child: str | None) -> dict[str, Any]:
        """Сам человек или его привязанный ребёнок."""
        user = me()
        if not child:
            return user
        try:
            return family.child_of(db, user["id"], child)
        except family.FamilyError as e:
            raise ToolError(str(e)) from e

    def owner() -> dict[str, Any]:
        user = me()
        if user["email"] != config.owner_email:
            raise ToolError("Это может только владелец сервера")
        return user

    def day_result(user: dict[str, Any], day: date) -> dict[str, Any]:
        result = balance.day_balance(db, user, day)
        # В детском профиле расход по часам не участвует, поэтому и время их обновления ни к чему.
        return result if user["parent_id"] else {**result, "garmin_updated_at": iso(user["last_sync_at"])}

    def check_order(start: date, end: date) -> None:
        if end < start:
            raise ToolError("Конец периода раньше начала")

    def check_range(start: date, end: date, limit: int) -> None:
        if not 0 <= (end - start).days < limit:
            raise ToolError(f"Период должен быть от 1 до {limit} дней")

    @mcp.tool(annotations=WRITE)
    def log_meal(
        request_id: Annotated[
            str, Field(description="Новый случайный код, например UUID. При повторе того же вызова — прежний")
        ],
        name: Annotated[str, Field(description="Название блюда")],
        eaten_at: Annotated[str, Field(description="Когда съедено, ISO 8601. Без пояса — местное время человека")],
        kcal: float,
        protein_g: float,
        fat_g: float,
        carbs_g: float,
        source: Annotated[Source, Field(description="Откуда вес: фото, описание, кухонные весы, этикетка")],
        confidence: Annotated[Confidence, Field(description="Насколько точна оценка")],
        alcohol_g: float = 0,
        items: Annotated[
            list[dict[str, Any]] | None,
            Field(
                description="Весь состав: name, grams, kcal, protein_g, fat_g, carbs_g, а также brand и note (как "
                "приготовлено, этикетка), если известны"
            ),
        ] = None,
        nutrients: Annotated[
            dict[str, float] | None,
            Field(
                description="Витамины и минералы на всю порцию, оценка по типичному составу продуктов. Чего не можешь "
                "оценить, пропусти. folate_mcg — в DFE, vitamin_a_mcg — в RAE, vitamin_b3_mg — в NE, epa_dha_mg — "
                f"сумма EPA и DHA. Поля: {', '.join(nutrition.NUTRIENTS)}"
            ),
        ] = None,
        note: Annotated[str | None, Field(description="Прочее: где, с кем, самочувствие, допущения оценки")] = None,
        meal_type: MealType | None = None,
        description: Annotated[
            str | None,
            Field(description="Слова человека о еде почти дословно и что видно на фото: оно само не хранится"),
        ] = None,
        child: Child = None,
    ) -> dict[str, Any]:
        """Записать приём пищи с уже посчитанными калориями и БЖУ и получить остаток на день.

        Продукты, вес порций, калории и БЖУ определи сам по фото или описанию. Если неясность сильно меняет
        итог (масло, соус, размер порции), сначала задай один вопрос. Числа относятся ко всей съеденной порции.
        Сервер отклонит запись, если калории не сходятся с белками × 4 + углеводами × 4 + жирами × 9 +
        алкоголем × 7. Заполни и nutrients: без них не видно, каких витаминов и минералов человеку не хватает.
        """
        user = person(child)
        meal = dict(name=name, eaten_at=eaten_at, kcal=kcal, protein_g=protein_g, fat_g=fat_g, carbs_g=carbs_g,
                    alcohol_g=alcohol_g, source=source, confidence=confidence, items=items,
                    nutrients=nutrients, note=note, meal_type=meal_type, description=description)  # fmt: skip
        try:
            saved, created = nutrition.log(db, user, request_id, meal)
        except nutrition.InvalidMeal as e:
            raise ToolError(str(e)) from e
        return {"meal": saved, "already_saved": not created,
                "day": day_result(user, date.fromisoformat(saved["day"]))}  # fmt: skip

    @mcp.tool(annotations=WRITE)
    def update_meal(
        meal_id: str,
        name: str | None = None,
        eaten_at: str | None = None,
        kcal: float | None = None,
        protein_g: float | None = None,
        fat_g: float | None = None,
        carbs_g: float | None = None,
        alcohol_g: float | None = None,
        source: Source | None = None,
        confidence: Confidence | None = None,
        items: list[dict[str, Any]] | None = None,
        nutrients: dict[str, float] | None = None,
        note: str | None = None,
        meal_type: MealType | None = None,
        description: str | None = None,
        grams: Annotated[float | None, Field(description="Только для записи из log_dish: сколько съедено")] = None,
        share: Annotated[float | None, Field(description="Только для записи из log_dish: доля блюда")] = None,
        child: Child = None,
    ) -> dict[str, Any]:
        """Исправить запись о еде. Передай только то, что меняется; items и nutrients заменяются целиком.

        Для записи из сохранённого блюда меняй количество через grams или share, остальное сервер пересчитает.
        """
        user = person(child)
        given = dict(name=name, eaten_at=eaten_at, kcal=kcal, protein_g=protein_g, fat_g=fat_g, carbs_g=carbs_g,
                     alcohol_g=alcohol_g, source=source, confidence=confidence, items=items,
                     nutrients=nutrients, note=note, meal_type=meal_type, description=description)  # fmt: skip
        changes, warning = {k: v for k, v in given.items() if v is not None}, None
        try:
            if grams is None and share is None:
                saved = nutrition.update(db, user, meal_id, changes)
            else:
                saved, warning = dishes.change_portion(db, user, meal_id, changes, grams, share)
        except nutrition.InvalidMeal as e:
            raise ToolError(str(e)) from e
        return {"meal": saved, **({"warning": warning} if warning else {}),
                "day": day_result(user, date.fromisoformat(saved["day"]))}  # fmt: skip

    @mcp.tool(annotations=REMOVE)
    def delete_meal(meal_id: str, child: Child = None) -> dict[str, Any]:
        """Удалить запись о еде."""
        user = person(child)
        try:
            gone = nutrition.delete(db, user["id"], meal_id)
        except nutrition.InvalidMeal as e:
            raise ToolError(str(e)) from e
        return {"deleted": gone, "day": day_result(user, date.fromisoformat(gone["day"]))}

    @mcp.tool(annotations=READ)
    def find_meals(
        query: Annotated[str, Field(description="Слова из названия или состава. Пусто — последние записи")] = "",
        limit: Annotated[int, Field(ge=1, le=50)] = 10,
        child: Child = None,
    ) -> dict[str, Any]:
        """Найти прошлые записи о еде, например чтобы записать привычное блюдо ещё раз.

        more — подошло больше, чем показано: уточни query или увеличь limit.
        """
        found = nutrition.find(db, person(child)["id"], query, limit + 1)
        return {"meals": found[:limit], **({"more": True} if len(found) > limit else {})}

    @mcp.tool(annotations=READ)
    def get_food_diary(
        start: Day,
        end: Annotated[date | None, Field(description="Последний день. Пусто — только start")] = None,
        child: Child = None,
    ) -> dict[str, Any]:
        """Подробный дневник питания за период до 31 дня: что человек ел, во сколько, порции, состав, описание.

        Для вопросов «что я ел вчера». Отвечай по времени: блюдо, сколько съедено и из чего оно, затем калории и БЖУ,
        в конце итог дня. Не своди ответ к одним цифрам. День без записей в ответе отсутствует: это «не записано»,
        а не «не ел».
        """
        check_range(start, end or start, 31)
        user = person(child)
        return {"today": str(balance.today(user)),
                "days": nutrition.diary(db, user["id"], str(start), str(end or start))}  # fmt: skip

    @mcp.tool(annotations=READ)
    def find_dishes(
        query: Annotated[
            str, Field(description="Слова из названия, состава или заметки, лучше без окончаний. Пусто — все блюда")
        ] = "",
        include_finished: Annotated[bool, Field(description="Показать и съеденные готовки")] = False,
        limit: Annotated[int, Field(ge=1, le=50, description="Сколько блюд каждого вида")] = 10,
    ) -> dict[str, Any]:
        """Найти сохранённые блюда: regular — постоянные, batches — готовки, сначала новые, с остатком в left.

        Числа блюда относятся ко всему weight_g, рядом есть per_100g. Если по словам ничего нет, вызови без query:
        человек мог назвать блюдо иначе. more — подошло больше, чем показано: уточни query или увеличь limit.
        left считается по записям человека, без учёта того, что съели другие.
        """
        return dishes.find(db, me(), query, include_finished, limit)

    @mcp.tool(annotations=WRITE)
    def save_dish(
        request_id: Annotated[
            str, Field(description="Новый случайный код, например UUID. При повторе того же вызова — прежний")
        ],
        kind: Annotated[
            DishKind, Field(description="regular — постоянное блюдо; batch — одна конкретная готовка, например рагу")
        ],
        name: Annotated[str, Field(description="Название, по которому человек его вспомнит")],
        source: Annotated[Source, Field(description="Откуда числа: фото, описание, кухонные весы, этикетка")],
        confidence: Annotated[Confidence, Field(description="Насколько точна оценка")],
        weight_g: Annotated[
            float | None,
            Field(
                description="regular — вес одной порции. batch — вес всего готового блюда без посуды, не сырых "
                "продуктов. Неизвестен — не указывай"
            ),
        ] = None,
        items: Annotated[
            list[dict[str, Any]] | None,
            Field(description="Продукты на всё блюдо: name, grams, kcal, protein_g, fat_g, carbs_g"),
        ] = None,
        kcal: Annotated[
            float | None, Field(description="На весь weight_g, не на 100 г. Пусто — сервер сложит items")
        ] = None,
        protein_g: float | None = None,
        fat_g: float | None = None,
        carbs_g: float | None = None,
        alcohol_g: float | None = None,
        nutrients: Annotated[
            dict[str, float] | None, Field(description="Витамины и минералы на всё блюдо, поля как в log_meal")
        ] = None,
        cooked_on: Annotated[
            date | None, Field(description="Только batch: когда приготовлено. Пусто — сегодня")
        ] = None,
        note: Annotated[str | None, Field(description="Короткая пометка")] = None,
        description: Annotated[str | None, Field(description="Рецепт и рассказ человека почти дословно")] = None,
    ) -> dict[str, Any]:
        """Сохранить блюдо, чтобы потом записывать порции одним словом. В дневник и баланс оно само не попадает.

        Если у каждого продукта в items есть калории и БЖУ, итог не указывай: сервер сложит сам.
        """
        user = me()
        dish = dict(kind=kind, name=name, weight_g=weight_g, items=items, kcal=kcal, protein_g=protein_g, fat_g=fat_g,
                    carbs_g=carbs_g, alcohol_g=alcohol_g, nutrients=nutrients, cooked_on=cooked_on, source=source,
                    confidence=confidence, note=note, description=description)  # fmt: skip
        try:
            saved, created = dishes.save(db, user, request_id, dish)
        except nutrition.InvalidMeal as e:
            raise ToolError(str(e)) from e
        return {"dish": saved, "already_saved": not created}

    @mcp.tool(annotations=WRITE)
    def log_dish(
        request_id: Annotated[
            str, Field(description="Новый случайный код, например UUID. При повторе того же вызова — прежний")
        ],
        dish_id: Annotated[str, Field(description="id из find_dishes или save_dish")],
        eaten_at: Annotated[str, Field(description="Когда съедено, ISO 8601. Без пояса — местное время человека")],
        grams: Annotated[float | None, Field(description="Сколько граммов съедено")] = None,
        share: Annotated[
            float | None,
            Field(
                description="Вместо граммов. regular — число порций, обычно 1; batch — доля всего блюда, 0.25 — "
                "четверть кастрюли"
            ),
        ] = None,
        confidence: Annotated[Confidence | None, Field(description="Пусто — как у блюда")] = None,
        note: str | None = None,
        meal_type: MealType | None = None,
        description: Annotated[str | None, Field(description="Слова человека об этой еде почти дословно")] = None,
    ) -> dict[str, Any]:
        """Записать съеденную порцию сохранённого блюда и получить остаток на день. Калории и БЖУ считает сервер.

        Укажи что-то одно: grams или share. Если есть warning, передай его человеку.
        """
        user = me()
        try:
            saved, created, warning = dishes.log(db, user, request_id, dish_id, eaten_at, grams, share,
                                                 {"confidence": confidence, "note": note, "meal_type": meal_type,
                                                  "description": description})  # fmt: skip
        except nutrition.InvalidMeal as e:
            raise ToolError(str(e)) from e
        return {"meal": saved, "already_saved": not created, **({"warning": warning} if warning else {}),
                "day": day_result(user, date.fromisoformat(saved["day"]))}  # fmt: skip

    @mcp.tool(annotations=WRITE)
    def update_dish(
        dish_id: str,
        name: str | None = None,
        weight_g: float | None = None,
        items: list[dict[str, Any]] | None = None,
        kcal: float | None = None,
        protein_g: float | None = None,
        fat_g: float | None = None,
        carbs_g: float | None = None,
        alcohol_g: float | None = None,
        nutrients: dict[str, float] | None = None,
        cooked_on: date | None = None,
        source: Source | None = None,
        confidence: Confidence | None = None,
        note: str | None = None,
        description: str | None = None,
        finished: Annotated[bool | None, Field(description="Только batch: доели, раздали или выбросили")] = None,
    ) -> dict[str, Any]:
        """Исправить сохранённое блюдо. Передай только то, что меняется; items и nutrients заменяются целиком.

        Исправление готовки (batch) пересчитывает все её порции в дневнике, в том числе за прошлые дни. Записи
        постоянного блюда (regular) не меняются: чтобы пересчитать одну, повтори её grams или share в update_meal.
        Новая готовка того же блюда — это новый save_dish, а не исправление старой.
        """
        user = me()
        given = dict(name=name, weight_g=weight_g, items=items, kcal=kcal, protein_g=protein_g, fat_g=fat_g,
                     carbs_g=carbs_g, alcohol_g=alcohol_g, nutrients=nutrients, cooked_on=cooked_on, source=source,
                     confidence=confidence, note=note, description=description, finished=finished)  # fmt: skip
        try:
            saved, recalculated = dishes.update(db, user, dish_id, {k: v for k, v in given.items() if v is not None})
        except nutrition.InvalidMeal as e:
            raise ToolError(str(e)) from e
        return {"dish": saved, "meals_recalculated": recalculated}

    @mcp.tool(annotations=REMOVE)
    def delete_dish(dish_id: str) -> dict[str, Any]:
        """Удалить сохранённое блюдо. Записи в дневнике остаются. Съеденную готовку не удаляй, а отметь finished."""
        try:
            return {"deleted": dishes.delete(db, me(), dish_id)}
        except nutrition.InvalidMeal as e:
            raise ToolError(str(e)) from e

    @mcp.tool(annotations=READ)
    def get_day_balance(
        day: Annotated[date | None, Field(description="Дата ГГГГ-ММ-ДД. Пусто — сегодня")] = None,
        child: Child = None,
    ) -> dict[str, Any]:
        """Сколько ещё можно съесть сегодня (калории и БЖУ) или итог прошедшего дня: дефицит или избыток.

        Для ребёнка — съеденное и остаток от нормы, которую задал родитель.
        """
        user = person(child)
        return day_result(user, day or balance.today(user))

    @mcp.tool(annotations=READ)
    def get_totals(
        sections: Annotated[list[Section], Field(min_length=1, description="Только то, о чём спросил человек")],
        start: Annotated[date | None, Field(description="Первый день. Пусто — с самой первой записи")] = None,
        end: Annotated[date | None, Field(description="Последний день. Пусто — по сегодня")] = None,
        group_by: Annotated[
            Literal["week", "month", "year"] | None,
            Field(description="Добавить такой же итог за каждую неделю (с понедельника), месяц или год"),
        ] = None,
        child: Child = None,
    ) -> dict[str, Any]:
        """Готовые итоги и средние за период любой длины, хоть за всё время. Для «сколько всего» и «в среднем».

        Сам ничего не складывай и период на части не дели: для разбивки есть group_by. Список тренировок даёт
        get_activities, еду по дням — get_food_diary, баланс по дням и настоящий расход — get_period_summary.
        activities — число, километры, общее время и время в движении, набор высоты, калории, темп, пульс. running в
        by_sport — весь бег вместе с дорожкой и трейлом, состав в types.
        calories — расход (активные калории с поправкой active_factor, как в балансе), отдельно числа часов и
        баланс с едой. food — калории и БЖУ. nutrients — витамины и минералы в среднем за день, как в
        get_nutrient_report. supplements — сколько добавок принято. steps — шаги, километры, этажи, минуты
        интенсивности. sleep — сон в среднем за ночь. heart — пульс покоя, HRV, стресс, Body Battery. water — вода.
        weight — вес и его изменение. fitness — VO2max и фитнес-возраст.
        days — за сколько дней есть данные, average_per_day считается по ним. Если их намного меньше, чем дней в
        периоде, скажи об этом. Время — часы:минуты или часы:минуты:секунды. today_not_included — где сегодняшний
        незаконченный день не учтён.
        """
        user = person(child)
        if child and (extra := [s for s in sections if s not in totals.CHILD_SECTIONS]):
            raise ToolError(f"О ребёнке доступны только {', '.join(totals.CHILD_SECTIONS)}, а не {', '.join(extra)}")
        if user["parent_id"] and "calories" in sections:
            raise ToolError("В детском профиле нет расхода и дефицита. Съеденное смотри в food")
        now = balance.today(user)
        end = end or now
        if start:
            check_order(start, end)
            if start > now:
                raise ToolError("Этот период ещё не наступил")
        try:
            return totals.totals(db, user, sections, start, end, group_by)
        except totals.TooLong as e:
            raise ToolError(str(e)) from e

    @mcp.tool(annotations=READ)
    def get_period_summary(start: Day, end: Day, child: Child = None) -> dict[str, Any]:
        """Баланс и вес по дням и оценка настоящего расхода. Сегодняшний незаконченный день не учитывается.

        Длина периода не ограничена, но daily — строки по дням — есть только до 180 дней. Просто итоги и средние,
        разбивка по месяцам и остальные показатели — в get_totals.

        real_spend_estimate показывает настоящий расход по весу и дневнику и предлагает поправку к активным
        калориям Garmin или, без часов, новую дневную норму. Предложи её человеку, а менять через set_targets можно
        только с его согласия.
        """
        check_order(start, end)
        user = person(child)
        if start >= balance.today(user):
            raise ToolError("В периоде нет ни одного законченного дня")
        return balance.period(db, user, start, end)

    @mcp.tool(annotations=READ)
    def get_nutrient_report(
        start: Annotated[date | None, Field(description="Пусто — последние 7 законченных дней")] = None,
        end: Annotated[date | None, Field(description="Последний день. Пусто — только start")] = None,
        child: Child = None,
    ) -> dict[str, Any]:
        """Каких витаминов и минералов хватает, а каких нет: в среднем за день, из еды и добавок, рядом с нормой.

        Для вопросов «чего мне не хватает». Период любой длины; сегодня считается, только если спросить один этот день.
        summary: enough — норма набрана; low — меньше нормы, сначала самое низкое; not_enough_data — в записях о еде
        вещество почти не указано, вывод делать нельзя; above_limit — выше безопасного предела; left_for_today — ещё не
        набрано сегодня. food_data_share — для какой доли калорий вещество известно. limit_applies_to: supplements —
        предел только для добавок. Предел vitamin_b3_mg относится к никотиновой кислоте, у никотинамида он намного выше.
        Нормы — для взрослых, не для беременных и кормящих: им личные нормы называет врач.
        meals_with_gaps — записи, где не указано больше половины веществ. Предложи дополнить их через
        update_meal: возьми прежние nutrients из дневника и передай вместе с новыми.
        Если есть dish_id, дополни само блюдо через update_dish.
        """
        user = person(child)
        now = balance.today(user)
        if start is None:
            if end is not None:
                raise ToolError("Укажи start")
            start, end = now - timedelta(days=7), now - timedelta(days=1)
        end = end or start
        check_order(start, end)
        if start > now or (start == now and end > now):
            raise ToolError("Этот период ещё не наступил")
        return micronutrients.report(db, user, start, end)

    @mcp.tool(annotations=WRITE)
    def set_nutrient_norms(
        sex: Literal["male", "female"] | None = None,
        birth_year: Annotated[int | None, Field(description="Год рождения")] = None,
        goals: Annotated[
            dict[str, float] | None,
            Field(description="Личные нормы в день от врача или самого человека. Поля как в log_meal, 0 — убрать"),
        ] = None,
    ) -> dict[str, Any]:
        """Задать пол и год рождения, по ним сервер подберёт нормы витаминов и минералов, или личные нормы.

        Передай только то, что меняется. Личные нормы сам не придумывай. Действует и на прошлые дни.
        """
        user = me()
        if user["parent_id"]:
            raise ToolError("Это детский профиль: нормы здесь только для взрослых, для ребёнка их назовёт педиатр")
        try:
            return {"profile": micronutrients.set_profile(db, user, sex, birth_year, goals)}
        except nutrition.InvalidMeal as e:
            raise ToolError(str(e)) from e

    @mcp.tool(annotations=READ)
    def get_supplements(
        start: Annotated[date | None, Field(description="Приёмы с этого дня. Пусто — сегодня")] = None,
        end: Annotated[date | None, Field(description="Последний день. Пусто — только start")] = None,
        include_stopped: Annotated[bool, Field(description="Показать и те, что человек больше не пьёт")] = False,
    ) -> dict[str, Any]:
        """Добавки и витамины человека с составом, их приёмы за период до 92 дней и что сегодня ещё не отмечено."""
        user = me()
        start = start or end or balance.today(user)
        check_range(start, end or start, 92)
        return micronutrients.listing(db, user, start, end or start, include_stopped)

    @mcp.tool(annotations=WRITE)
    def save_supplement(
        request_id: Annotated[
            str, Field(description="Новый случайный код, например UUID. При повторе того же вызова — прежний")
        ],
        name: Annotated[str, Field(description="Название, по которому человек её вспомнит")],
        unit: Annotated[str, Field(description="Одна единица: капсула, таблетка, капля, мерная ложка 5 г")],
        nutrients: Annotated[
            dict[str, float] | None,
            Field(
                description="Сколько веществ в ОДНОЙ единице, поля как в log_meal. На этикетке часто указана порция из "
                "нескольких капсул: раздели. Бери чистое вещество, а не соль: магний, а не цитрат магния"
            ),
        ] = None,
        brand: str | None = None,
        other: Annotated[
            str | None, Field(description="Чего нет в списке полей, на одну единицу: креатин 5 г, коллаген 10 г")
        ] = None,
        daily_amount: Annotated[
            float | None, Field(description="Сколько единиц в день человек пьёт обычно. Пусто — не каждый день")
        ] = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        """Сохранить витамин или добавку с составом. Приём этим не записывается, для него есть log_supplements.

        Другой производитель или дозировка — это новая добавка, а прежнюю отметь stopped.
        """
        given = dict(name=name, unit=unit, nutrients=nutrients, brand=brand, other=other, daily_amount=daily_amount,
                     note=note)  # fmt: skip
        try:
            saved, created = micronutrients.save(db, me(), request_id, given)
        except nutrition.InvalidMeal as e:
            raise ToolError(str(e)) from e
        return {"supplement": saved, "already_saved": not created}

    @mcp.tool(annotations=WRITE)
    def update_supplement(
        supplement_id: str,
        name: str | None = None,
        unit: str | None = None,
        nutrients: dict[str, float] | None = None,
        brand: str | None = None,
        other: str | None = None,
        daily_amount: Annotated[float | None, Field(description="0 — больше не каждый день")] = None,
        note: str | None = None,
        stopped: Annotated[bool | None, Field(description="Человек больше её не пьёт. Прошлые приёмы остаются")] = None,
    ) -> dict[str, Any]:
        """Исправить добавку. Передай только то, что меняется; nutrients заменяются целиком.

        Исправленный состав действует и на прошлые приёмы. Если сменился сам продукт, сохрани новую добавку.
        """
        given = dict(name=name, unit=unit, nutrients=nutrients, brand=brand, other=other, daily_amount=daily_amount,
                     note=note, stopped=stopped)  # fmt: skip
        changes = {k: v for k, v in given.items() if v is not None}
        try:
            return {"supplement": micronutrients.update(db, me(), supplement_id, changes)}
        except nutrition.InvalidMeal as e:
            raise ToolError(str(e)) from e

    @mcp.tool(annotations=WRITE)
    def log_supplements(
        request_id: Annotated[
            str, Field(description="Новый случайный код, например UUID. При повторе того же вызова — прежний")
        ],
        taken: Annotated[
            list[dict[str, Any]],
            Field(
                description="Что принято: supplement_id из get_supplements и amount — число единиц. Без amount берётся "
                "daily_amount добавки или 1"
            ),
        ],
        taken_at: Annotated[str | None, Field(description="ISO 8601, местное время. Пусто — сейчас")] = None,
    ) -> dict[str, Any]:
        """Записать, что человек принял добавки. Можно сразу несколько.

        above_limit — что за этот день выше безопасного предела с учётом еды: скажи об этом спокойно.
        """
        user = me()
        try:
            saved, created, day = micronutrients.take(db, user, request_id, taken, taken_at)
        except nutrition.InvalidMeal as e:
            raise ToolError(str(e)) from e
        above = micronutrients.above_limit(db, user, day)
        return {"intakes": saved, "already_saved": not created, **({"above_limit": above} if above else {})}

    @mcp.tool(annotations=REMOVE)
    def delete_supplement_intake(
        intake_id: Annotated[str, Field(description="id приёма из get_supplements")],
    ) -> dict[str, Any]:
        """Удалить ошибочную запись о приёме добавки. Сама добавка остаётся."""
        try:
            return {"deleted": micronutrients.delete_intake(db, me()["id"], intake_id)}
        except nutrition.InvalidMeal as e:
            raise ToolError(str(e)) from e

    @mcp.tool(annotations=READ)
    def get_health_data(kind: Kind, start: Day, end: Day) -> dict[str, Any]:
        """Данные Garmin по дням. Итоги и средние за период любой длины — в get_totals.

        Сначала бери summary: шаги, калории, пульс, стресс, Body Battery, вода, дыхание.
        По дням, до 92 дней: sleep — сон; hrv — вариабельность пульса; weight — вес, в том числе записанный в чате;
        stress — минуты по уровням стресса; steps; hydration; vo2max; weight_goal; fitness_age — раз в неделю;
        wellness_activity — дыхательные практики и Health Snapshot.
        Подробно: sleep_detail — фазы и ряды одной ночи (1 день); heart_rate и hrv_detail (3 дня);
        body_battery, spo2 и food_log (7 дней); day_summary (14 дней); menstrual_day и menstrual_summary (31 день).
        food_log — дневник еды из Garmin. В баланс он не входит, не складывай его с едой из Health Hub.
        Без дат, последнее значение до end: profile_settings, heart_rate_zones, activity_types.
        Только из загруженного архива Garmin, свежих дней там нет: stress_detail, respiration и
        body_battery_detail — стресс, дыхание и Body Battery в течение дня (3 дня);
        фазы сна (sleepLevels) в sleep_detail; hydration_log — каждая запись о воде; nutrition_daily — съеденные
        калории из MyFitnessPal, в баланс не входят; personal_records и gear — рекорды и снаряжение, без дат.
        """
        check_range(start, end, KIND_DAYS.get(kind, 92))
        user = me()
        if kind in SNAPSHOTS or kind in ARCHIVE_SNAPSHOTS:
            row = db.one("SELECT day, payload FROM garmin_daily WHERE user_id = ? AND kind = ? AND day <= ? "
                         "ORDER BY day DESC LIMIT 1", user["id"], kind, str(end))  # fmt: skip
            return {"kind": kind, "days": {row["day"]: json.loads(row["payload"])} if row else {}}
        if kind in DETAILED:
            rows = db.detail(user["id"], kind, str(start), str(end))
        else:
            rows = db.daily(user["id"], kind, str(start), str(end))
        if kind == "sleep":
            rows = {d: {k: p[k] for k in SLEEP_FIELDS if p.get(k) is not None} for d, p in rows.items()}
        elif kind == "weight":
            kilos = balance.weights(db, user["id"], str(start), str(end))
            rows = {d: {"weight_kg": kg, "garmin": (rows.get(d) or {}).get("latestWeight")} for d, kg in kilos.items()}
        return {"kind": kind, "days": rows, "garmin_updated_at": iso(user["last_sync_at"])}

    @mcp.tool(annotations=READ)
    def get_activities(
        start: Day,
        end: Day,
        activity_id: Annotated[int | None, Field(description="Одна тренировка со всеми полями и планом")] = None,
    ) -> dict[str, Any]:
        """Список тренировок по одной за период до 366 дней, сначала новые.

        Их калории уже входят в активные калории дня.
        Нужны только итоги, по месяцам или больше чем за год, — вызови get_totals, список для этого не нужен.
        Список полный, сколько бы их ни было: дробить год на части не нужно, за несколько лет вызывай по году.
        rows — тренировки, значения в том же порядке, что columns; null — Garmin поля не дал.
        count и by_type — готовые итоги за период: число, метры, секунды и калории. Бери их, сам не складывай.
        """
        user = me()
        if activity_id is not None:
            row = db.one("SELECT payload FROM activities WHERE user_id = ? AND id = ?", user["id"], activity_id)
            if row is None:
                raise ToolError("Такой тренировки нет")
            extra = {
                name: unpack(found["payload"])
                for name, kind in (("detail", "activity_detail"), ("workouts", "activity_workouts"))
                if (found := db.one("SELECT payload FROM garmin_detail WHERE user_id = ? AND kind = ? AND key = ? "
                                    "AND payload IS NOT NULL", user["id"], kind, str(activity_id)))
            }  # fmt: skip
            return {"activity": json.loads(row["payload"]), **extra}
        check_range(start, end, 366)
        rows = db.all("SELECT payload FROM activities WHERE user_id = ? AND day BETWEEN ? AND ? "
                      "ORDER BY day DESC, payload ->> '$.startTimeLocal' DESC, id DESC",
                      user["id"], str(start), str(end))  # fmt: skip
        return activity_table([json.loads(row["payload"]) for row in rows])

    @mcp.tool(annotations=WRITE)
    def set_targets(
        kcal_delta: Annotated[
            float | None,
            Field(
                ge=-1500,
                le=1500,
                description="Цель к расходу: -400 — дефицит 400 ккал, 300 — профицит, 0 — вес",
            ),
        ] = None,
        protein_g: Annotated[float | None, Field(ge=0, le=500)] = None,
        fat_g: Annotated[float | None, Field(ge=0, le=400)] = None,
        carbs_g: Annotated[
            float | None, Field(ge=0, le=1000, description="Пусто — углеводы забирают остаток калорий")
        ] = None,
        carbs_from_remaining: Annotated[bool, Field(description="Убрать цель по углеводам")] = False,
        active_factor: Annotated[
            float | None, Field(ge=0, le=1.5, description="Доля активных калорий Garmin, которой верим")
        ] = None,
        daily_burn_kcal: Annotated[
            float | None,
            Field(ge=800, le=8000, description="Расход в день без Garmin, вместе с обычной активностью"),
        ] = None,
        timezone: Annotated[str | None, Field(description="Часовой пояс, например Europe/Madrid")] = None,
    ) -> dict[str, Any]:
        """Настроить дефицит или профицит, БЖУ, дневной расход без Garmin, поправку и часовой пояс. Действует с
        сегодняшнего дня.

        Передай только то, что меняется. Прошлые дни считаются по прежним целям.
        """
        user = me()
        goals = (kcal_delta, protein_g, fat_g, carbs_g, active_factor, daily_burn_kcal)
        if user["parent_id"] and (carbs_from_remaining or any(g is not None for g in goals)):
            raise ToolError("Это детский профиль: норму задаёт и меняет только родитель из своего аккаунта")
        if timezone is not None:
            if timezone not in available_timezones():
                raise ToolError("Неизвестный часовой пояс")
            db.update_user(user["id"], timezone=timezone)
            user["timezone"] = timezone
        day = str(balance.today(user))
        current = balance.target_for(db, user["id"], day)
        given = dict(kcal_delta=kcal_delta, protein_g=protein_g, fat_g=fat_g, carbs_g=carbs_g,
                     active_factor=active_factor, daily_burn_kcal=daily_burn_kcal)  # fmt: skip
        changes = {k: v for k, v in given.items() if v is not None}
        if carbs_from_remaining:
            changes["carbs_g"] = None
        if changes:
            new = {**{k: current[k] for k in balance.DEFAULT_TARGET}, **changes}
            # Имена колонок — ключи DEFAULT_TARGET, не ввод человека.
            db.run(
                f"INSERT OR REPLACE INTO targets (user_id, from_day, {', '.join(new)}) "
                f"VALUES ({', '.join('?' * (len(new) + 2))})",
                user["id"], day, *new.values(),
            )  # fmt: skip
        if user["parent_id"]:
            return {"timezone": user["timezone"], "day": day_result(user, date.fromisoformat(day))}
        return {"target": balance.target_for(db, user["id"], day), "timezone": user["timezone"],
                "day": day_result(user, date.fromisoformat(day))}  # fmt: skip

    @mcp.tool(annotations=READ)
    def estimate_daily_burn(
        sex: Literal["male", "female"],
        age: Annotated[int, Field(ge=18, le=100)],
        height_cm: Annotated[float, Field(ge=120, le=230)],
        weight_kg: Annotated[float, Field(ge=30, le=350)],
        activity: Annotated[
            Literal["sedentary", "light", "moderate", "high", "very_high"],
            Field(
                description="sedentary — сидячий день; light — спорт 1–3 раза в неделю; moderate — 3–5; "
                "high — 6–7; very_high — тяжёлый физический труд"
            ),
        ],
    ) -> dict[str, Any]:
        """Посчитать дневной расход калорий для человека без Garmin. Только для взрослых.

        Ничего не сохраняет: покажи число человеку и после согласия передай daily_burn_kcal в set_targets.
        """
        if me()["parent_id"]:
            raise ToolError("Это детский профиль: формула рассчитана на взрослых, норму задаёт родитель")
        return {**balance.estimate_burn(sex, age, height_cm, weight_kg, activity),
                "note": "Оценка по формуле Миффлина — Сан-Жеора. Через три недели записей еды и веса "
                        "get_period_summary предложит более точное число."}  # fmt: skip

    @mcp.tool(annotations=WRITE)
    def log_weight(
        weight_kg: Annotated[float, Field(ge=20, le=400)],
        day: Annotated[date | None, Field(description="Дата ГГГГ-ММ-ДД. Пусто — сегодня")] = None,
    ) -> dict[str, Any]:
        """Записать вес, если его не присылают весы Garmin. Новая запись за тот же день заменяет прежнюю."""
        user = me()
        chosen = day or balance.today(user)
        if chosen > balance.today(user):
            raise ToolError("Этот день ещё не наступил")
        db.put_daily(user["id"], "weight_manual", str(chosen), {"weight_kg": weight_kg})
        return {"day": str(chosen), "weight_kg": balance.weights(db, user["id"], str(chosen), str(chosen))[str(chosen)]}

    @mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True))
    async def sync_now() -> dict[str, Any]:
        """Забрать из Garmin свежую сводку и тренировки. Не чаще раза в 10 минут."""
        user = me()
        if not user["garmin_key"]:
            raise ToolError("Garmin не подключён, обновлять нечего. Дневник питания работает и без него")
        started = time.time()
        if started - min(user["last_sync_at"], user["last_activities_at"]) < 600:
            note = "Данные обновлялись меньше 10 минут назад"
        else:
            try:
                await sync.refresh(user["id"])
            except GarminError as e:
                raise ToolError(str(e)) from e
            fresh = me()["last_activities_at"] >= started
            note = "Обновлено" if fresh else "Сводка обновлена, но список тренировок Garmin не отдал. Повторите позже"
        user = me()
        return {"note": note, "day": day_result(user, balance.today(user))}

    def garmin_history(user_id: str) -> dict[str, Any]:
        progress = sync.progress(user_id)
        return progress | {"history_paused_until": iso(progress["history_paused_until"])} if progress else {}

    @mcp.tool(annotations=READ)
    async def connection_status() -> dict[str, Any]:
        """Состояние Garmin, загрузки истории, копий на Google Диск и список подключённых приложений."""
        user = me()
        return {
            "email": user["email"], "timezone": user["timezone"],
            **({"child_profile": {"parent": family.parent_email(db, user), "parent_can": PARENT_CAN}}
               if user["parent_id"] else {}),
            "children": [c["email"] for c in family.children(db, user["id"])],
            "garmin": {"connected": True, "updated_at": iso(user["last_sync_at"]),
                       "activities_updated_at": iso(user["last_activities_at"]), "error": user["garmin_error"],
                       **garmin_history(user["id"])}
            if user["garmin_key"] else {"connected": False, "note": "Не обязателен: дневник питания работает и так"},
            "garmin_archive": archives.status(user["id"]),
            "backup": {"drive_connected": bool(user["google_refresh"]), "last_at": iso(user["last_backup_at"]),
                       "error": user["backup_error"]},
            "apps": [{**a, "refreshed_at": iso(a["refreshed_at"])} for a in await auth.apps(user["id"])],
            **({"recent_login_steps": [{**step, "at": iso(step["at"])} for step in auth.journal]}
               if user["email"] == config.owner_email else {}),
        }  # fmt: skip

    @mcp.tool(annotations=REMOVE)
    def disconnect_app(
        app_id: Annotated[str, Field(description="app_id из connection_status")],
    ) -> dict[str, Any]:
        """Отключить от Health Hub одно приложение человека. Данные и остальные приложения не меняются."""
        if not auth.disconnect(me()["id"], app_id):
            raise ToolError("Такое приложение не подключено")
        return {"disconnected": True}

    @mcp.tool(annotations=WRITE)
    def connect_garmin() -> dict[str, Any]:
        """Дать одноразовую ссылку, по которой человек подключит Garmin или заменит истёкший ключ.

        Не проси прислать ключ в чат.
        """
        link = auth.put("garmin_link", {}, LINK_TTL, me()["id"])
        return {"url": f"{config.public_url}/garmin?id={link}", "valid_minutes": LINK_TTL // 60}

    @mcp.tool(annotations=WRITE)
    def import_garmin_archive() -> dict[str, Any]:
        """Дать ссылку для загрузки полного архива Garmin: подробный пульс, стресс, Body Battery и сон за все годы.

        Через API Garmin отдаёт подробные ряды только за последние месяцы. Архив человек запрашивает на
        garmin.com/account/datamanagement (Request Data Export), ZIP приходит на почту. Уже сохранённое не меняется.
        Ход и итог загрузки смотри в connection_status, поле garmin_archive.
        """
        link = auth.put("archive_link", {}, ARCHIVE_LINK_TTL, me()["id"])
        return {"url": f"{config.public_url}/garmin/archive?id={link}", "valid_minutes": ARCHIVE_LINK_TTL // 60}

    @mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True))
    async def backup_now() -> dict[str, Any]:
        """Сохранить копию всех данных на Google Диск человека сейчас. Ночью это происходит само."""
        user_id = me()["id"]
        try:
            async with sync.locks[user_id]:
                return await backup.run(db, sync.google, sync.data_dir, user_id)
        except GoogleError as e:
            raise ToolError(str(e)) from e

    @mcp.tool(annotations=REMOVE)
    def manage_access(action: Literal["list", "add", "remove"], email: str | None = None) -> dict[str, Any]:
        """Кому можно пользоваться сервером. Доступно только владельцу.

        remove закрывает человеку доступ, но не удаляет его данные.
        """
        owner()
        if action != "list":
            address = (email or "").strip().lower()
            if address.count("@") != 1 or len(address) > 254:
                raise ToolError("Нужен адрес Google-аккаунта")
            if action == "add":
                db.run("INSERT OR IGNORE INTO invites VALUES (?, ?)", address, time.time())
            else:
                db.run("DELETE FROM invites WHERE email = ?", address)
        rows = db.all("SELECT email FROM invites ORDER BY email")
        return {"owner": config.owner_email, "invited": [r["email"] for r in rows]}

    @mcp.tool(annotations=REMOVE)
    def manage_child(
        action: Literal["list", "link", "unlink"],
        child_email: Annotated[str | None, Field(description="Адрес, который родитель сам назвал")] = None,
    ) -> dict[str, Any]:
        """Детские профили владельца сервера: показать, привязать существующий аккаунт ребёнка, отвязать.

        link делает аккаунт детским: записи сохраняются, прежние цели перестают действовать, норму дальше задаёт
        только родитель, и он видит дневник, съеденное и остаток. Привязывай только аккаунт своего ребёнка: повтори
        человеку адрес и получи подтверждение. unlink возвращает обычный аккаунт и закрывает родителю доступ к нему.
        """
        user = owner()
        result: dict[str, Any] = {}
        if action != "list":
            if not child_email:
                raise ToolError("Нужна почта ребёнка")
            try:
                if action == "link":
                    result["already_linked"] = not family.link(db, user, child_email)
                else:
                    db.update_user(family.child_of(db, user["id"], child_email)["id"], parent_id=None)
            except family.FamilyError as e:
                raise ToolError(str(e)) from e
        kids = family.children(db, user["id"])
        return {**result, "children": [
            {"email": c["email"], "norm": balance.child_day(db, c, balance.today(c))["norm"]} for c in kids
        ]}  # fmt: skip

    @mcp.tool(annotations=WRITE)
    def set_child_norm(
        child_email: Annotated[str, Field(description="Почта привязанного ребёнка")],
        norm_kcal: Annotated[
            float, Field(ge=1000, le=6000, description="Сколько калорий в день. Число называет родитель")
        ],
        protein_g: Annotated[float | None, Field(ge=0, le=500)] = None,
        fat_g: Annotated[float | None, Field(ge=0, le=400)] = None,
        carbs_g: Annotated[float | None, Field(ge=0, le=1000)] = None,
    ) -> dict[str, Any]:
        """Задать ребёнку дневную норму. Может только его родитель. Действует с сегодняшнего дня.

        Норма заменяется целиком: не указал БЖУ — цели по ним нет. Число не придумывай и не считай по взрослой формуле:
        если родитель его не знает, посоветуй спросить педиатра.
        """
        child = person(child_email)
        if not child["parent_id"]:
            raise ToolError("Нужна почта привязанного ребёнка")
        family.set_norm(db, child, norm_kcal, protein_g, fat_g, carbs_g)
        return {"day": day_result(child, balance.today(child))}

    @mcp.tool(annotations=REMOVE)
    async def delete_my_data(
        confirm_email: Annotated[str, Field(description="Адрес, который человек сам написал для подтверждения")],
        child: Child = None,
    ) -> dict[str, Any]:
        """Безвозвратно удалить с сервера все данные человека и отключить Garmin. Копии на его Диске останутся.

        С child родитель удаляет данные ребёнка. Из детского профиля удалить всё нельзя, это делает родитель.
        Вызывай только после прямой просьбы и подтверждения.
        """
        user = person(child)
        if user["parent_id"] and not child:
            raise ToolError("Это детский профиль: удалить все данные может родитель из своего аккаунта")
        if family.children(db, user["id"]):
            raise ToolError("Сначала удали данные привязанных детей или отвяжи их через manage_child")
        if confirm_email.strip().lower() != user["email"]:
            raise ToolError("Адрес не совпадает с аккаунтом")
        async with sync.locks[user["id"]]:
            db.run("DELETE FROM users WHERE id = ?", user["id"])
            sync.remove_files(user["id"])
        return {"deleted": True}
