from __future__ import annotations

import json
import re
import shutil
import time
from datetime import datetime
from io import StringIO
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
from bs4 import BeautifulSoup
from selenium import webdriver
from selenium.common.exceptions import TimeoutException
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait


URL = "https://markets.hankyung.com/index-info/industry"
OUTPUT_PATH = Path("data.json")
KST = ZoneInfo("Asia/Seoul")


def clean_text(value: Any) -> str:
    if value is None:
        return ""

    text = str(value).strip()
    text = text.replace("\xa0", " ")
    text = re.sub(r"\s+", " ", text)
    return text


def normalize_column(value: Any) -> str:
    return re.sub(r"\s+", "", clean_text(value))


def parse_number(value: Any) -> float | None:
    text = clean_text(value)
    text = text.replace(",", "").replace("%", "")
    text = text.replace("−", "-").replace("＋", "+")
    text = re.sub(r"[^0-9.+-]", "", text)

    if text in {"", "+", "-", ".", "+.", "-."}:
        return None

    try:
        return float(text)
    except ValueError:
        return None


def flatten_column(column: Any) -> str:
    if isinstance(column, tuple):
        parts = [
            clean_text(part)
            for part in column
            if clean_text(part)
            and not clean_text(part).startswith("Unnamed")
        ]
        return " ".join(parts)

    return clean_text(column)


def find_column(
    columns: list[str],
    required_keywords: list[str],
) -> str | None:
    for column in columns:
        normalized = normalize_column(column)

        if all(keyword in normalized for keyword in required_keywords):
            return column

    return None


def build_driver() -> webdriver.Chrome:
    options = Options()
    options.add_argument("--headless=new")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-gpu")
    options.add_argument("--window-size=1920,3000")
    options.add_argument("--lang=ko-KR")
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_argument(
        "--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/145.0.0.0 Safari/537.36"
    )

    driver_path = shutil.which("chromedriver")

    if driver_path:
        return webdriver.Chrome(
            service=Service(driver_path),
            options=options,
        )

    # GitHub Actions의 Selenium Manager가 설치된 Chrome에 맞는
    # 드라이버를 자동으로 선택합니다.
    return webdriver.Chrome(options=options)


def wait_for_industry_data(driver: webdriver.Chrome) -> None:
    def page_loaded(browser: webdriver.Chrome) -> bool:
        body = browser.find_element(By.TAG_NAME, "body").text
        return (
            "업종등락" in body
            and "업종명" in body
            and "등락률" in body
        )

    WebDriverWait(driver, 60).until(page_loaded)

    # 자바스크립트가 표의 행을 마저 그릴 시간을 조금 더 줍니다.
    time.sleep(4)

    # 지연 로딩 대응을 위해 페이지 아래까지 한 번 스크롤합니다.
    driver.execute_script(
        "window.scrollTo(0, document.body.scrollHeight);"
    )
    time.sleep(2)
    driver.execute_script("window.scrollTo(0, 0);")
    time.sleep(1)


def fetch_rendered_html() -> str:
    driver = build_driver()

    try:
        driver.get(URL)
        wait_for_industry_data(driver)
        html = driver.page_source

        if "업종명" not in html or "등락률" not in html:
            raise RuntimeError(
                "브라우저 화면에는 접속했지만 업종 표가 완성되지 않았습니다."
            )

        return html

    except TimeoutException as exc:
        body_preview = ""

        try:
            body_preview = driver.find_element(
                By.TAG_NAME,
                "body",
            ).text[:1000]
        except Exception:
            pass

        raise RuntimeError(
            "한국경제 업종등락 페이지 로딩 시간이 초과되었습니다. "
            f"화면 일부: {body_preview}"
        ) from exc

    finally:
        driver.quit()


def extract_market_date(html: str) -> str | None:
    text = BeautifulSoup(
        html,
        "html.parser",
    ).get_text(" ", strip=True)

    patterns = [
        r"(\d{4}\.\d{2}\.\d{2})\s*장마감",
        r"(\d{4}\.\d{2}\.\d{2})\s*장중",
        r"(\d{4}-\d{2}-\d{2})\s*장마감",
    ]

    for pattern in patterns:
        match = re.search(pattern, text)

        if match:
            return match.group(1).replace(".", "-")

    return None


def parse_industry_tables(html: str) -> list[dict[str, Any]]:
    try:
        tables = pd.read_html(StringIO(html))
    except ValueError as exc:
        raise RuntimeError(
            "렌더링된 페이지에서 HTML 표를 찾지 못했습니다."
        ) from exc

    matching_tables: list[pd.DataFrame] = []

    for raw_table in tables:
        table = raw_table.copy()
        table.columns = [
            flatten_column(column)
            for column in table.columns
        ]

        columns = list(table.columns)
        name_column = find_column(columns, ["업종"])
        rate_column = find_column(columns, ["등락률"])

        if name_column and rate_column:
            matching_tables.append(table)

    if not matching_tables:
        discovered = []

        for raw_table in tables:
            discovered.append(
                [flatten_column(column) for column in raw_table.columns]
            )

        raise RuntimeError(
            "업종명·등락률 열이 있는 표를 찾지 못했습니다. "
            f"발견한 표의 열: {discovered[:10]}"
        )

    rows: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    for table_index, table in enumerate(matching_tables):
        columns = list(table.columns)
        name_column = find_column(columns, ["업종"])
        rate_column = find_column(columns, ["등락률"])

        if not name_column or not rate_column:
            continue

        # 원본 페이지는 일반적으로 코스피 표가 먼저,
        # 코스닥 표가 다음 순서로 렌더링됩니다.
        if table_index == 0:
            inferred_market = "코스피"
        elif table_index == 1:
            inferred_market = "코스닥"
        else:
            inferred_market = f"시장 {table_index + 1}"

        market_column = (
            find_column(columns, ["시장"])
            or find_column(columns, ["구분"])
            or find_column(columns, ["소속"])
        )

        for _, row in table.iterrows():
            industry = clean_text(row.get(name_column))

            if (
                not industry
                or industry.lower() == "nan"
                or industry in {"업종", "업종명", "합계", "평균"}
                or industry.startswith("Unnamed")
            ):
                continue

            change_rate = parse_number(row.get(rate_column))

            if change_rate is None:
                continue

            market = inferred_market

            if market_column:
                explicit_market = clean_text(row.get(market_column))

                if (
                    explicit_market
                    and explicit_market.lower() != "nan"
                ):
                    market = explicit_market

            dedupe_key = (market, industry)

            if dedupe_key in seen:
                continue

            seen.add(dedupe_key)
            rows.append(
                {
                    "industry": industry,
                    "changeRate": round(change_rate, 2),
                    "market": market,
                }
            )

    if not rows:
        raise RuntimeError(
            "업종 표는 찾았지만 유효한 업종명과 등락률을 읽지 못했습니다."
        )

    return rows


def build_payload() -> dict[str, Any]:
    html = fetch_rendered_html()
    market_date = extract_market_date(html)
    rows = parse_industry_tables(html)

    strongest = sorted(
        rows,
        key=lambda item: item["changeRate"],
        reverse=True,
    )[:5]

    weakest = sorted(
        rows,
        key=lambda item: item["changeRate"],
    )[:5]

    chart_rows = sorted(
        strongest + weakest,
        key=lambda item: item["changeRate"],
        reverse=True,
    )

    return {
        "sourceName": "한국경제 업종등락",
        "sourceUrl": URL,
        "marketDate": market_date,
        "updatedAt": datetime.now(KST).strftime(
            "%Y-%m-%d %H:%M:%S KST"
        ),
        "strongestTop5": strongest,
        "weakestTop5": weakest,
        "chartRows": chart_rows,
        "allRows": rows,
    }


def main() -> None:
    payload = build_payload()

    OUTPUT_PATH.write_text(
        json.dumps(
            payload,
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    print(f"전체 업종 수: {len(payload['allRows'])}")
    print(
        "강한 업종 TOP 5:",
        [
            f"{row['market']} {row['industry']} "
            f"{row['changeRate']:+.2f}%"
            for row in payload["strongestTop5"]
        ],
    )
    print(
        "약한 업종 WORST 5:",
        [
            f"{row['market']} {row['industry']} "
            f"{row['changeRate']:+.2f}%"
            for row in payload["weakestTop5"]
        ],
    )
    print("data.json 생성 완료")


if __name__ == "__main__":
    main()
