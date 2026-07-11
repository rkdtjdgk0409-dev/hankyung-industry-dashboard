from __future__ import annotations

import json
import re
from datetime import datetime
from io import StringIO
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import requests
from bs4 import BeautifulSoup

URL = "https://markets.hankyung.com/index-info/industry"
OUTPUT_PATH = Path("data.json")
KST = ZoneInfo("Asia/Seoul")

SESSION = requests.Session()
SESSION.headers.update(
    {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/145.0.0.0 Safari/537.36"
        ),
        "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
        "Referer": "https://markets.hankyung.com/",
    }
)


def clean_text(value) -> str:
    text = str(value).strip()
    text = text.replace("\xa0", " ")
    text = re.sub(r"\s+", " ", text)
    return text


def normalize_column(value) -> str:
    return re.sub(r"\s+", "", clean_text(value))


def parse_number(value) -> float | None:
    text = clean_text(value)
    text = text.replace(",", "").replace("%", "")
    text = re.sub(r"[^0-9.+-]", "", text)

    if text in {"", "+", "-", ".", "+.", "-."}:
        return None

    try:
        return float(text)
    except ValueError:
        return None


def find_col(columns: list[str], keywords: list[str]) -> str | None:
    normalized = {col: normalize_column(col) for col in columns}

    for col, norm in normalized.items():
        if all(keyword in norm for keyword in keywords):
            return col

    return None


def fetch_html() -> str:
    response = SESSION.get(URL, timeout=30)
    response.raise_for_status()
    response.encoding = response.apparent_encoding or response.encoding or "utf-8"
    return response.text


def extract_market_date(html: str) -> str | None:
    text = BeautifulSoup(html, "html.parser").get_text(" ", strip=True)
    match = re.search(r"(\d{4}\.\d{2}\.\d{2})\s*장마감", text)

    if match:
        return match.group(1).replace(".", "-")

    return None


def parse_tables(html: str) -> list[pd.DataFrame]:
    return pd.read_html(StringIO(html))


def extract_industry_rows(html: str) -> list[dict]:
    tables = parse_tables(html)
    rows: list[dict] = []
    seen: set[tuple[str, float]] = set()

    for table in tables:
        df = table.copy()

        df.columns = [
            clean_text(" ".join(col) if isinstance(col, tuple) else col)
            for col in df.columns
        ]

        columns = list(df.columns)
        name_col = find_col(columns, ["업종"])
        rate_col = find_col(columns, ["등락률"])

        if not name_col or not rate_col:
            continue

        # 선택적 시장 컬럼
        market_col = (
            find_col(columns, ["시장"])
            or find_col(columns, ["구분"])
            or find_col(columns, ["소속"])
        )

        for _, row in df.iterrows():
            name = clean_text(row.get(name_col, ""))

            if (
                not name
                or "업종" == name
                or name.startswith("Unnamed")
                or name in {"합계", "평균"}
            ):
                continue

            rate = parse_number(row.get(rate_col))

            if rate is None:
                continue

            market = clean_text(row.get(market_col, "")) if market_col else ""

            key = (name, rate)
            if key in seen:
                continue
            seen.add(key)

            rows.append(
                {
                    "industry": name,
                    "changeRate": round(rate, 2),
                    "market": market,
                }
            )

    if not rows:
        raise RuntimeError(
            "업종등락 표를 찾지 못했습니다. "
            "원본 페이지 구조가 변경되었을 수 있습니다."
        )

    return rows


def build_payload() -> dict:
    html = fetch_html()
    market_date = extract_market_date(html)
    rows = extract_industry_rows(html)

    sorted_rows = sorted(rows, key=lambda item: item["changeRate"], reverse=True)
    strongest = sorted_rows[:5]
    weakest = sorted(rows, key=lambda item: item["changeRate"])[:5]

    chart_rows = strongest + weakest
    chart_rows = sorted(chart_rows, key=lambda item: item["changeRate"], reverse=True)

    return {
        "sourceName": "한국경제 업종등락",
        "sourceUrl": URL,
        "marketDate": market_date,
        "updatedAt": datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S KST"),
        "strongestTop5": strongest,
        "weakestTop5": weakest,
        "chartRows": chart_rows,
        "allRows": rows,
    }


def main() -> None:
    payload = build_payload()
    OUTPUT_PATH.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    print(
        "data.json 생성 완료 - "
        f"강한 업종 {len(payload['strongestTop5'])}개, "
        f"약한 업종 {len(payload['weakestTop5'])}개"
    )


if __name__ == "__main__":
    main()
