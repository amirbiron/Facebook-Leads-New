import os
import json
import openai
from logger import get_logger

log = get_logger("Classifier")

# אתחול lazy — אם אין מפתח, הקליינט ייווצר עם מפתח ריק
# ושגיאה תתפס בזמן קריאת API (לא בזמן import)
client = openai.OpenAI(api_key=os.environ.get("OPENAI_API_KEY", "sk-missing"))

# ── רשימת מודלים לפי סדר עדיפות (auto-fallback כשמודל יוצא מתוקף) ──
# gpt-4.1, gpt-4.1-mini ו-gpt-4o-mini נסגרים ב-14.1.2027, ו-gpt-6-luna הוא
# המחליף ש-OpenAI ממליצה עליו לשלושתם. gpt-6.2-sol הוא הגיבוי.
# מקור: https://developers.openai.com/api/docs/deprecations.md
_MODEL_PRIORITY = [
    "gpt-6-luna",
    "gpt-6.2-sol",
]

# פרמטרים לבקשה, לכל מודל בנפרד. כל מודל ב-_MODEL_PRIORITY חייב כאן רשומה
# מפורשת, גם ריקה ({}), והטסט test_every_priority_model_has_request_params אוכף.
# reasoning_effort שייך למודל ולא לקריאה: מודל בלי reasoning (למשל gpt-4.1-mini
# או gpt-4o-mini) דוחה אותו ב-400 "Unrecognized request argument supplied:
# reasoning_effort" (נמדד מול ה-API, 12.2026). פרמטר גלובלי היה מפיל כל קריאה
# אחרי מעבר למודל גיבוי כזה, וכל הפוסטים בסבב היו נפסלים.
# הערכים הנתמכים (Chat Completions):
#   gpt-6-luna — none, low, medium, high, xhigh, max.
#     https://developers.openai.com/api/docs/models/gpt-6-luna.md
#   gpt-6.2-sol — low, medium, high, xhigh. none נדחה ב-400.
#     https://developers.openai.com/api/docs/guides/reasoning#reasoning-effort
# low ולא none ב-gpt-6-luna: ב-none פוסט גבולי קיבל הכרעות הפוכות בשלוש ריצות זהות.
_MODEL_REQUEST_PARAMS: dict[str, dict] = {
    "gpt-6-luna": {"reasoning_effort": "low"},
    "gpt-6.2-sol": {"reasoning_effort": "low"},
}

# תקציב הניסיון החוזר כשתשובה נקטעה במגבלת max_completion_tokens. טוקני ה-reasoning
# נספרים באותה מגבלה, ופוסט שנקטע פעם אחת ייקטע שוב באותו תקציב. המספר הוא ההמלצה
# של OpenAI: "OpenAI recommends reserving at least 25,000 tokens for reasoning and
# outputs when you start experimenting with these models."
# מקור: https://developers.openai.com/api/docs/guides/reasoning.md ("Allocating space for reasoning")
# התקציב הרגיל נשאר צר (1,024 / 2,500): העלות היא לפי מה שנוצר בפועל, אבל המגבלה
# הצרה חוסמת ריצה שיצאה משליטה. התקציב הגדול נפתח רק לתשובה שבאמת צריכה אותו.
_TRUNCATION_RETRY_MAX_TOKENS = 25_000


class ClassificationIncomplete(Exception):
    """התשובה נקטעה במגבלת הטוקנים גם אחרי הניסיון החוזר בתקציב הגדול.

    זה כישלון ולא הכרעה: אסור לפרש תשובה קטועה כ"לא רלוונטי" (באג #25).
    """

# מודל פעיל — כל תהליך מתחיל מהראשון ברשימה. מעבר למודל גיבוי נשמר בזיכרון
# בלבד ולא ב-DB: מודל גיבוי שמור היה גובר על שינוי מכוון של _MODEL_PRIORITY
# בקוד, ושגיאה חולפת הייתה מורידה מודל לצמיתות (באג #21).
_active_model: str | None = None


def _get_active_model() -> str:
    """מחזיר את המודל הפעיל — הראשון ברשימה, או מודל גיבוי אם הראשון נכשל בתהליך הזה."""
    global _active_model
    if _active_model is None:
        _active_model = _MODEL_PRIORITY[0]
        log.info(f"מודל סיווג פעיל: {_active_model} {_MODEL_REQUEST_PARAMS.get(_active_model, {})}")
    return _active_model


def _rotate_model(failed_model: str) -> str | None:
    """מסובב למודל הבא ברשימה אחרי שמודל נכשל (deprecated/not found).
    המעבר נשמר בזיכרון בלבד — ה-restart הבא מתחיל שוב מהראשון ברשימה.
    מחזיר None אם אין עוד מודלים. עוטף מסביב לתחילת הרשימה אם הגענו לסוף.
    """
    global _active_model
    try:
        idx = _MODEL_PRIORITY.index(failed_model)
    except ValueError:
        idx = -1
    next_idx = (idx + 1) % len(_MODEL_PRIORITY)
    new_model = _MODEL_PRIORITY[next_idx]
    if new_model == failed_model:
        # רק מודל אחד ברשימה — אין לאן לעבור
        log.error("כל המודלים ברשימה נכשלו — אין fallback נוסף")
        return None
    _active_model = new_model
    log.warning(
        f"מודל {failed_model} לא זמין — עובר ל-{new_model} "
        f"{_MODEL_REQUEST_PARAMS.get(new_model, {})}"
    )
    return new_model


def _is_model_deprecated_error(e: openai.APIError) -> bool:
    """בודק אם השגיאה מעידה שהמודל יצא מתוקף או לא קיים."""
    msg = str(e).lower()
    if hasattr(e, "status_code"):
        # 404 = model not found, 410 = gone/deprecated
        if e.status_code in (404, 410):
            return True
    deprecated_hints = ["deprecated", "decommissioned", "does not exist",
                        "model not found", "invalid model", "not available"]
    return any(hint in msg for hint in deprecated_hints)


# קריטריוני סיווג — ברירת מחדל (ניתן לעדכן דרך הפאנל או משתנה סביבה CLASSIFICATION_CRITERIA)
# אם לא הוגדר — ברירת מחדל ריקה (חובה להגדיר דרך env/פאנל לפני הפעלה).
_CLASSIFICATION_CRITERIA_DEFAULT = os.environ.get("CLASSIFICATION_CRITERIA", "").strip()


def _get_classification_criteria() -> str:
    """טוען קריטריוני סיווג מ-DB עם fallback לברירת מחדל."""
    try:
        from database import get_config
        custom = get_config("classification_criteria")
        if custom and custom.strip():
            return custom
    except Exception:
        pass
    return _CLASSIFICATION_CRITERIA_DEFAULT


def _build_system_prompt() -> str:
    return _get_classification_criteria() + """

החזר JSON בלבד, ללא טקסט נוסף:
{"relevant": true/false, "reason": "משפט קצר בעברית"}"""


def _build_batch_system_prompt() -> str:
    return _get_classification_criteria() + """

תקבל מספר פוסטים ממוספרים. החזר מערך JSON בלבד, ללא טקסט נוסף.
כל איבר במערך מתאים לפוסט לפי הסדר:
[{"relevant": true/false, "reason": "משפט קצר בעברית"}, ...]"""


def _chat_completion(system: str, user: str, max_tokens: int,
                     call_type: str = "single") -> str:
    """קריאת Chat Completion עם auto-fallback למודל הבא אם הנוכחי deprecated.

    תשובה שנקטעה במגבלת הטוקנים נשלחת שוב, פעם אחת, עם
    _TRUNCATION_RETRY_MAX_TOKENS. אם גם היא נקטעה — זורק ClassificationIncomplete.
    """
    model = _get_active_model()
    tried: set[str] = set()
    budget = max_tokens
    while True:
        try:
            response = client.chat.completions.create(
                model=model,
                max_completion_tokens=budget,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                **_MODEL_REQUEST_PARAMS.get(model, {}),
            )
            # שמירת נתוני שימוש (טוקנים ועלות)
            _track_usage(response, model, call_type)
            if not response.choices:
                return ""
            choice = response.choices[0]
            if getattr(choice, "finish_reason", None) == "length":
                # טוקני ה-reasoning נספרים בתוך max_completion_tokens, והמגבלה
                # יכולה להיגמר לפני שנכתבה תשובה גלויה. תשובה ריקה או JSON קטוע
                # אינם הכרעה, ולכן לא מחזירים אותם לקורא.
                # מקור: https://developers.openai.com/api/docs/guides/token-counting.md
                reasoning = _reasoning_tokens(response)
                if budget < _TRUNCATION_RETRY_MAX_TOKENS:
                    log.warning(
                        f"תשובת {model} נקטעה במגבלת {budget} טוקנים "
                        f"(reasoning: {reasoning}) — מנסה שוב עם "
                        f"{_TRUNCATION_RETRY_MAX_TOKENS} ({call_type})"
                    )
                    budget = _TRUNCATION_RETRY_MAX_TOKENS
                    continue
                raise ClassificationIncomplete(
                    f"תשובת {model} נקטעה במגבלת {budget} טוקנים גם בניסיון החוזר "
                    f"(reasoning: {reasoning}, {call_type})"
                )
            return choice.message.content or ""
        except openai.APIError as e:
            if _is_model_deprecated_error(e):
                tried.add(model)
                next_model = _rotate_model(model)
                if next_model is None or next_model in tried:
                    raise  # כל המודלים נוסו — מעלים את השגיאה
                model = next_model
                continue
            raise  # שגיאה אחרת (rate limit, server error) — מעלים


def _reasoning_tokens(response):
    """כמה מטוקני הפלט היו reasoning. None אם ה-API לא דיווח."""
    details = getattr(getattr(response, "usage", None), "completion_tokens_details", None)
    return getattr(details, "reasoning_tokens", None)


def _track_usage(response, model: str, call_type: str):
    """שומר נתוני שימוש מתשובת API ל-DB.

    completion_tokens כולל גם את טוקני ה-reasoning, שמחויבים כטוקני פלט —
    לכן העלות לפי completion_tokens נכונה גם למודלים עם reasoning.
    מקור: https://developers.openai.com/api/docs/guides/token-counting.md
    """
    try:
        usage = getattr(response, "usage", None)
        if usage is None:
            return
        prompt_tokens = getattr(usage, "prompt_tokens", 0) or 0
        completion_tokens = getattr(usage, "completion_tokens", 0) or 0
        total_tokens = getattr(usage, "total_tokens", 0) or 0
        from database import save_api_usage
        save_api_usage(model, prompt_tokens, completion_tokens, total_tokens, call_type)
        log.debug(
            f"[USAGE] {model}: {prompt_tokens}+{completion_tokens}={total_tokens} tokens "
            f"(reasoning: {_reasoning_tokens(response)}) ({call_type})"
        )
    except Exception as e:
        log.warning(f"שגיאה בשמירת נתוני שימוש: {e}")


# חסרים קריטריוני סיווג: מצב הגדרה ולא כישלון, ולכן "failed": False (ראו classify_post).
_NO_CRITERIA_RESULT = {"relevant": False, "reason": "לא הוגדרו קריטריוני סיווג", "failed": False}


def _failed_result(reason: str) -> dict:
    """תוצאה של סיווג שנכשל — לא הכרעה.

    "failed": True אומר לקורא שהמודל לא ענה, ולא שענה "לא". run_cycle שולח פוסט
    כזה לטלגרם לבדיקה ידנית במקום לזרוק אותו: הפוסט כבר סומן כנראה לפני
    הסיווג, ולכן "לא רלוונטי" כאן פירושו ליד שאובד לתמיד (באג #25).
    "relevant" נשאר False, כדי שקורא שבודק רק אותו לעולם לא ישלח כישלון כליד.
    """
    return {"relevant": False, "reason": reason, "failed": True}


def classify_post(content: str, group_name: str) -> dict:
    """מסווג פוסט אחד. לא זורק.

    תמיד מחזיר {"relevant", "reason", "failed"}, בכל מסלול. "failed": True —
    הסיווג נכשל (שגיאת API, JSON שבור, תשובה ריקה או קטועה, הכרעה בלי
    relevant בוליאני), והתוצאה אינה הכרעה.
    חסרים קריטריוני סיווג — "failed": False: זה מצב הגדרה, לא תקלה, וסימון
    כישלון היה שולח כל פוסט לטלגרם בכל סבב עד שהקריטריונים יוגדרו.
    """
    if not _get_classification_criteria():
        log.error("לא הוגדרו קריטריוני סיווג (CLASSIFICATION_CRITERIA / פאנל) — מדלג על סיווג")
        return _NO_CRITERIA_RESULT.copy()
    try:
        log.debug(f"שולח לסיווג: {content[:80]}...")
        raw_text = _chat_completion(
            system=_build_system_prompt(),
            user=f"קבוצה: {group_name}\n\nפוסט:\n{content[:1000]}",
            max_tokens=1024,
            call_type="single",
        )

        log.debug(f"תשובה גולמית מ-API: {raw_text[:200]}")

        if not raw_text.strip():
            log.warning("API החזיר תשובה ריקה")
            return _failed_result("תשובה ריקה מ-API")

        result = _normalize_result(_parse_json_response(raw_text))
        log.debug(f"תוצאה: relevant={result.get('relevant')} reason={result.get('reason', '')}")
        return result
    except json.JSONDecodeError as e:
        log.error(f"שגיאה בפירוש JSON: {e} | תשובה: {raw_text[:300]}")
        return _failed_result("שגיאה בפירוש תשובה")
    except ClassificationIncomplete as e:
        log.error(f"הסיווג נכשל: {e}")
        return _failed_result("התשובה נקטעה במגבלת הטוקנים")
    except openai.APIError as e:
        status = getattr(e, "status_code", "?")
        log.error(f"שגיאת API: {status} {e}")
        return _failed_result(f"שגיאת API: {status}")
    except Exception as e:
        log.error(f"שגיאה בסיווג: {type(e).__name__}: {e}", exc_info=True)
        return _failed_result("שגיאה בסיווג")


def _parse_json_response(raw_text: str):
    """חילוץ JSON (אובייקט או מערך) מתשובת API, כולל עטיפת markdown."""
    text = raw_text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
    return json.loads(text)


def _normalize_result(result) -> dict:
    """מבטיח שתוצאת סיווג היא dict, ש-relevant שלה בוליאני ושה-reason שלה מחרוזת.

    כאן תשובת ה-AI נכנסת למערכת, ולכן זה המקום לאכוף את החוזה. ה-AI יכול
    להחזיר "reason": null או מספר. בלי הנרמול, None הגיע ל-_escape_markdown
    ב-send_lead, זרק TypeError ועצר את הסבב — והפוסטים שכבר סומנו כנראו
    לא חזרו (באג #23). רק הטיפוס של reason משתנה; שאר השדות עוברים כמו שהם.

    לא-dict (למשל null במערך) זורק TypeError — ואז הקורא נופל לנתיב השגיאה
    הקיים שלו: classify_batch עובר לסיווג בודד (באג #9), classify_post מחזיר
    תוצאה עם "failed": True.

    relevant שאינו bool (חסר, null, "false" כמחרוזת, 1) זורק TypeError באותו
    נתיב. בלי הבדיקה, הכרעה פגומה הייתה מסומנת "failed": False ועוקפת את
    הבדיקה הידנית: relevant חסר נקרא כ"לא" (ליד אבוד), ו-"false" כמחרוזת
    נקרא כ"כן" (מחרוזת לא ריקה היא truthy), כלומר ליד שגוי (באג #25).
    """
    if not isinstance(result, dict):
        raise TypeError(f"תוצאת סיווג אינה אובייקט: {type(result).__name__}")
    if not isinstance(result.get("relevant"), bool):
        raise TypeError(
            f"relevant בתוצאת הסיווג אינו בוליאני: {type(result.get('relevant')).__name__}"
        )
    reason = result.get("reason")
    # "failed" נקבע כאן ולא מגיע מה-AI: מפתח כזה בתשובת המודל נדרס.
    return {**result, "reason": "" if reason is None else str(reason), "failed": False}


def classify_batch(posts: list[dict], batch_size: int = 5) -> list[dict]:
    """סיווג מספר פוסטים בבקשה אחת ל-API.

    Args:
        posts: רשימת מילונים עם מפתחות 'content' ו-'group'.
        batch_size: כמה פוסטים לשלוח בכל בקשה (ברירת מחדל: 5).

    Returns:
        רשימה באותו סדר, כל איבר {'relevant': bool, 'reason': str, 'failed': bool}.
        'failed': True — הסיווג של הפוסט נכשל גם בבאצ' וגם בסיווג הבודד (ראו classify_post).
    """
    if not posts:
        return []
    if not _get_classification_criteria():
        log.error("לא הוגדרו קריטריוני סיווג (CLASSIFICATION_CRITERIA / פאנל) — מדלג על סיווג")
        return [_NO_CRITERIA_RESULT.copy() for _ in posts]

    all_results: list[dict] = []

    for start in range(0, len(posts), batch_size):
        batch = posts[start : start + batch_size]
        log.info(f"סיווג באצ' {start // batch_size + 1}: {len(batch)} פוסטים (מתוך {len(posts)})")

        # בניית prompt מרובה פוסטים
        parts = []
        for idx, post in enumerate(batch, 1):
            content = post.get("content", "")[:1000]
            group = post.get("group", "")
            parts.append(f"--- פוסט {idx} ---\nקבוצה: {group}\n\n{content}")
        user_message = "\n\n".join(parts)

        try:
            raw_text = _chat_completion(
                system=_build_batch_system_prompt(),
                user=user_message,
                max_tokens=max(1024, 500 * len(batch)),
                call_type="batch",
            )

            log.debug(f"תשובה באצ': {raw_text[:300]}")

            if not raw_text.strip():
                log.warning("API החזיר תשובה ריקה בבאצ' — fallback לסיווג בודד")
                for post in batch:
                    all_results.append(classify_post(post["content"], post["group"]))
                continue

            parsed = _parse_json_response(raw_text)

            # אם API החזיר אובייקט בודד במקום מערך (באצ' של 1)
            if isinstance(parsed, dict):
                parsed = [parsed]

            if not isinstance(parsed, list) or len(parsed) != len(batch):
                log.warning(
                    f"אורך תשובה ({len(parsed) if isinstance(parsed, list) else 'N/A'}) "
                    f"לא תואם לבאצ' ({len(batch)}) — fallback לסיווג בודד"
                )
                for post in batch:
                    all_results.append(classify_post(post["content"], post["group"]))
                continue

            # אוספים תוצאות לרשימה זמנית — אם אלמנט לא תקין, ה-exception
            # ייתפס לפני שמוסיפים תוצאות חלקיות ל-all_results
            batch_results = []
            for idx, result in enumerate(parsed):
                result = _normalize_result(result)
                log.debug(
                    f"פוסט {start + idx + 1}: "
                    f"relevant={result.get('relevant')} reason={result.get('reason', '')}"
                )
                batch_results.append(result)
            all_results.extend(batch_results)

        except json.JSONDecodeError as e:
            log.error(f"שגיאה בפירוש JSON בבאצ': {e} — fallback לסיווג בודד")
            for post in batch:
                all_results.append(classify_post(post["content"], post["group"]))
        except ClassificationIncomplete as e:
            log.error(f"{e} — fallback לסיווג בודד")
            for post in batch:
                all_results.append(classify_post(post["content"], post["group"]))
        except openai.APIError as e:
            status = getattr(e, "status_code", "?")
            log.error(f"שגיאת API בבאצ': {status} {e} — fallback לסיווג בודד")
            for post in batch:
                all_results.append(classify_post(post["content"], post["group"]))
        except Exception as e:
            log.error(f"שגיאה בסיווג באצ': {type(e).__name__}: {e} — fallback לסיווג בודד", exc_info=True)
            for post in batch:
                all_results.append(classify_post(post["content"], post["group"]))

    return all_results
