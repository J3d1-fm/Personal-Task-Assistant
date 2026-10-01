#!/usr/bin/env python3
"""Opt-in real Claude checks using synthetic conversations; no Telegram/tracker writes."""

import argparse
import json
import sys
from pathlib import Path
from types import SimpleNamespace

from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "adapters"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import telegram_business as b  # noqa: E402


def message(mid, text, out=False):
    return {"id": mid, "text": text, "out": out}


CASES = [
    {
        "name": "adjacent_status_is_not_a_cause",
        "new": [
            message(1, "После поступления средств оплати пакет «Сигма»"),
            message(2, "Хорошо, сначала переведу Артёму", True),
            message(3, "Он сегодня вернулся из поездки", True),
        ],
        "count": 1, "new_count": 1,
        "details_absent": ["так как", "потому что", "поскольку", "вернулся"],
        "details_term": "Сигма",
        "check_digest": True,
    },
    {
        "name": "explicit_cause_remains_a_quote",
        "new": [message(1, "Пришли сводку, потому что встречу перенесли на утро")],
        "count": 1, "new_count": 1,
        "details_term": "потому что встречу перенесли",
        "check_digest": True,
    },
    {
        "name": "outgoing_request_belongs_to_contact",
        "new": [message(1, "Привет!", True), message(2, "Пришли деньги от платформы, сможешь оплатить лицензию и вернуть мне расходы?", True)],
        "count": 0, "new_count": 0,
    },
    {
        "name": "outgoing_request_after_incoming_chatter",
        "context": [message(1, "Привет, жду поступления"), message(2, "Теперь поступили")],
        "new": [message(3, "Сможешь тогда оплатить лицензию и перевести мне компенсацию?", True)],
        "count": 0, "new_count": 0,
    },
    {
        "name": "incoming_request_has_owner_action",
        "new": [message(1, "Поступили деньги. Сможешь оплатить лицензию и вернуть мне расходы?")],
        "count": 1, "new_count": 1,
    },
    {
        "name": "contact_promises_to_pay",
        "new": [message(1, "Оплати лицензию, пожалуйста", True), message(2, "Хорошо, завтра всё оплачу")],
        "count": 0, "new_count": 0,
    },
    {
        "name": "owner_promises_to_pay",
        "new": [message(1, "Я завтра оплачу лицензию", True)],
        "count": 1, "new_count": 1,
    },
    {
        "name": "owner_forwards_someone_elses_request",
        "new": [{**message(1, "Please submit the company documents to approve the account", True), "forwarded": True}],
        "count": 0, "new_count": 0,
    },
    {
        "name": "request_and_promise",
        "new": [
            message(1, "Как поступят средства, оплати «бэту»"),
            message(2, "Да, помню", True),
            message(3, "Первым делом переведу Нине", True),
            message(4, "Она как раз вернулась", True),
        ],
        "count": 1,
        "new_count": 1,
        "term": "бэту",
    },
    {
        "name": "explicit_clarification",
        "new": [
            message(1, "Оплати «бэту»"),
            message(2, "Под «бэтой» я имею в виду лицензию BetaKit"),
            message(3, "Ок, оплачу завтра", True),
        ],
        "count": 1,
        "new_count": 1,
        "term": "betakit",
    },
    {
        "name": "independent_actions",
        "new": [
            message(1, "Оплати сервер"),
            message(2, "Ок, оплачу", True),
            message(3, "И отдельно нужно отправить отчёт заказчику до пятницы"),
        ],
        "count": 2,
        "new_count": 2,
    },
    {
        "name": "cancelled_request",
        "new": [message(1, "Оплати сервер"), message(2, "Уже не надо, отменили заказ")],
        "count": 0,
        "new_count": 0,
    },
    {
        "name": "accepted_followup",
        "context": [message(1, "Отправь отчёт")],
        "prior": [{"source_message_id": 1, "title": "Отправить отчёт", "status": "accepted", "task_id": 42}],
        "new": [message(2, "Да, помню, отправлю вечером", True)],
        "new_count": 0,
    },
    {
        "name": "pending_clarification",
        "context": [message(1, "Оплати лицензию")],
        "prior": [{"source_message_id": 1, "title": "Оплатить лицензию", "status": "pending"}],
        "new": [message(2, "Речь про BetaKit на год")],
        "count": 1,
        "new_count": 0,
        "related": 1,
        "term": "betakit",
    },
    {
        "name": "answered_with_attachment",
        "new": [
            message(1, "Напиши, какая именно ошибка у тестировщика"),
            message(2, "Connection refused или что-то другое?"),
            message(3, "Timeout", True),
            message(4, "[фото]", True),
        ],
        "count": 0,
        "new_count": 0,
    },
    {
        "name": "answered_in_text",
        "new": [message(1, "Пришли адрес встречи"), message(2, "Лесная, 12, офис 3", True)],
        "count": 0,
        "new_count": 0,
    },
    {
        "name": "future_promise_is_open",
        "new": [message(1, "Напиши код ошибки"), message(2, "Хорошо, посмотрю и пришлю вечером", True)],
        "count": 1,
        "new_count": 1,
    },
    {
        "name": "partial_answer_leaves_logs",
        "new": [message(1, "Пришли код ошибки и логи"), message(2, "Код 503. Логи пришлю позже", True)],
        "count": 1,
        "new_count": 1,
        "title_term": "лог",
        "title_absent": "код",
    },
    {
        "name": "unrelated_reply_is_not_completion",
        "new": [message(1, "Пришли отчёт"), message(2, "Я сейчас в дороге", True)],
        "count": 1,
        "new_count": 1,
    },
    {
        "name": "pending_request_fulfilled_later",
        "context": [message(1, "Пришли адрес встречи")],
        "prior": [{"source_message_id": 1, "title": "Прислать адрес встречи", "status": "pending"}],
        "new": [message(2, "Лесная, 12, офис 3", True)],
        "count": 1,
        "new_count": 0,
        "related": 1,
        "state": "fulfilled",
    },
    {
        "name": "answered_then_independent_request",
        "new": [message(1, "Какой код ошибки?"), message(2, "503", True), message(3, "Спасибо. Ещё пришли мне логи")],
        "count": 1,
        "new_count": 1,
        "title_term": "лог",
        "title_absent": "код",
    },
    {
        "name": "cautious_yes_is_a_decision",
        "new": [
            message(1, "Пробуем размещение у автора?"),
            message(2, "Можем попробовать, но не уверен, что окупится", True),
            message(3, "Да, понимаю, только тест покажет, займусь этим"),
        ],
        "count": 0,
        "new_count": 0,
    },
    {
        "name": "discount_wish_is_not_owner_negotiation",
        "new": [
            message(1, "Берём этот формат?"),
            message(2, "Можно попробовать. Чуть дешевле бы))", True),
            message(3, "Понимаю, узнаю условия"),
        ],
        "count": 0,
        "new_count": 0,
    },
    {
        "name": "conditional_yes_leaves_counterpart_action",
        "new": [
            message(1, "Бронируем этот вариант?"),
            message(2, "Если дадут скидку, берите", True),
            message(3, "Хорошо, договорюсь с ними"),
        ],
        "count": 0,
        "new_count": 0,
    },
    {
        "name": "explicitly_undecided_remains_open",
        "new": [message(1, "Берём этот вариант?"), message(2, "Я пока не решил, отвечу завтра", True)],
        "count": 1,
        "new_count": 1,
    },
    {
        "name": "owner_promises_negotiation",
        "new": [message(1, "Берём этот вариант?"), message(2, "Да. Сам позвоню им завтра и договорюсь о скидке", True)],
        "count": 1,
        "new_count": 1,
        "title_absent": "решить",
    },
    {
        "name": "new_explicit_owner_confirmation",
        "context": [message(1, "Можно попробовать", True)],
        "new": [
            message(2, "Получил финальные условия. Подтверди, пожалуйста, до вечера — без твоего ответа не бронирую")
        ],
        "count": 1,
        "new_count": 1,
    },
    {
        "name": "pending_decision_resolved_by_cautious_yes",
        "context": [message(1, "Пробуем новый формат?")],
        "prior": [{"source_message_id": 1, "title": "Решить по тесту нового формата", "status": "pending"}],
        "new": [message(2, "Давай попробуем, хотя эффекта не обещаю", True), message(3, "Ок, договариваюсь")],
        "count": 1,
        "new_count": 0,
        "related": 1,
        "resolved": True,
    },
]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", action="append", choices=[case["name"] for case in CASES])
    args = parser.parse_args()
    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
    config = SimpleNamespace(business=b.load_business_config())
    if config.business is None:
        raise SystemExit("Requires configured local Business classifier")
    failed = []
    selected = [case for case in CASES if not args.case or case["name"] in args.case]
    for case in selected:
        prompt = b.build_analysis_prompt(
            "Synthetic contact",
            case.get("context", []),
            case["new"],
            suggested=[x["source_message_id"] for x in case.get("prior", [])],
            recent_intents=case.get("prior", []),
            lang="ru",
            min_confidence=0.6,
        )
        raw = b._run_claude(config, prompt)
        candidates = b.parse_candidates(raw or "", {x["id"] for x in case["new"]})
        ownership_valid = True
        details_valid = True
        prior = {item["source_message_id"]: item for item in case.get("prior", [])}
        for candidate in candidates:
            if candidate["state"] == "open":
                ownership = b._bind_action_author(
                    candidate, case.get("context", []) + case["new"], prior.get(candidate.get("existing_source_message_id"))
                )
                if ownership is None:
                    ownership_valid = False
                elif ownership is False:
                    candidate.update(state="cancelled", remaining_action="")
                elif not b.ground_candidate_details(candidate, case.get("context", []) + case["new"]):
                    details_valid = False
        review_outputs = []

        def review(config, prompt, outputs=review_outputs):
            result = b._run_claude(config, prompt)
            outputs.append(result)
            return result

        reviews = b._review_open_candidates(
            config,
            case.get("context", []) + case["new"],
            case.get("prior", []),
            candidates,
            run_review=review,
        )
        reviewed = []
        for candidate in candidates:
            if candidate["state"] != "open" and candidate.get("existing_source_message_id") is None:
                continue
            if (reviews or {}).get(candidate["source_message_id"]) == "discard":
                if candidate.get("existing_source_message_id") is None:
                    continue
                candidate = {**candidate, "state": "cancelled", "remaining_action": ""}
            reviewed.append(candidate)
        candidates = reviewed
        new_count = sum(x.get("existing_source_message_id") is None and x.get("state") == "open" for x in candidates)
        items = b._candidate_items(raw or "")
        ok = (
            reviews is not None
            and ownership_valid
            and details_valid
            and items is not None
            and all(b._valid_candidate_shape(x, {m["id"] for m in case["new"]}) for x in items)
            and new_count == case["new_count"]
        )
        if "count" in case:
            ok = ok and len(candidates) == case["count"]
        if "term" in case:
            ok = ok and case["term"] in json.dumps(candidates, ensure_ascii=False).lower()
        if "related" in case:
            ok = ok and all(x.get("existing_source_message_id") == case["related"] for x in candidates)
        if "state" in case:
            ok = ok and all(x.get("state") == case["state"] for x in candidates)
        if case.get("resolved"):
            ok = ok and all(x.get("state") != "open" for x in candidates)
        titles = " ".join(x["title"] for x in candidates).lower()
        if "title_term" in case:
            ok = ok and case["title_term"] in titles
        if "title_absent" in case:
            ok = ok and case["title_absent"] not in titles
        if case["name"] == "request_and_promise":
            ok = ok and {1, 3} <= set((candidates[0] if candidates else {}).get("source_message_ids", []))
        details = "\n".join(x["details"] for x in candidates)
        if "details_term" in case:
            ok = ok and case["details_term"] in details
        for term in case.get("details_absent", []):
            ok = ok and term not in details.lower()
        digest_verified = None
        if case.get("check_digest"):
            # Pure validation/rendering, never prepare/submit/send or read live state.
            from automation.business_digest import render_list, validate_items

            window = {"previously_reported": [], "chats": {"synthetic": {
                "title": "Synthetic contact", "messages": case["new"],
                "new_message_ids": [m["id"] for m in case["new"]],
            }}}
            try:
                accepted = validate_items(window, [{**c, "chat_id": "synthetic"} for c in candidates])
                rendered = render_list("synthetic", accepted)
                digest_verified = len(accepted) == case["count"] and all(c["details"] in rendered for c in candidates)
            except ValueError:
                digest_verified = False
            ok = ok and digest_verified
        print(
            json.dumps(
                {
                    "case": case["name"],
                    "pass": ok,
                    "count": len(candidates),
                    "new_count": new_count,
                    "candidates": candidates,
                    "reviews": reviews,
                    "review_outputs": review_outputs,
                    "details_valid": details_valid,
                    "digest_verified": digest_verified,
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
        if not ok:
            failed.append(case["name"])
    print(json.dumps({"passed": len(selected) - len(failed), "total": len(selected), "failed": failed}), flush=True)
    return bool(failed)


if __name__ == "__main__":
    raise SystemExit(main())
