from __future__ import annotations

import json
import re
import shutil
import time
from datetime import datetime
from io import StringIO
from pathlib import Path
from typing import Any
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import pandas as pd
import requests
from bs4 import BeautifulSoup
from selenium import webdriver
from selenium.common.exceptions import TimeoutException
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait


HANKYUNG_URL = "https://markets.hankyung.com/index-info/industry"
NAVER_GROUP_URL = "https://finance.naver.com/sise/sise_group.naver"
NAVER_GROUP_DETAIL_URL = (
    "https://finance.naver.com/sise/sise_group_detail.naver"
)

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
        "Referer": "https://finance.naver.com/",
    }
)


def clean_text(value: Any) -> str:
    if value is None:
        return ""

    text = str(value).strip()
    text = text.replace("\xa0", " ")
    text = re.sub(r"\s+", " ", text)
    return text


def normalize_name(value: Any) -> str:
    return re.sub(
        r"[^0-9A-Za-z가-힣]",
        "",
        clean_text(value),
    ).lower()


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
    time.sleep(4)

    driver.execute_script(
        "window.scrollTo(0, document.body.scrollHeight);"
    )
    time.sleep(2)
    driver.execute_script("window.scrollTo(0, 0);")
    time.sleep(1)


def fetch_hankyung_rendered_html() -> str:
    driver = build_driver()

    try:
        driver.get(HANKYUNG_URL)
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
        discovered = [
            [flatten_column(column) for column in table.columns]
            for table in tables[:10]
        ]
        raise RuntimeError(
            "업종명·등락률 열이 있는 표를 찾지 못했습니다. "
            f"발견한 표의 열: {discovered}"
        )

    rows: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    for table_index, table in enumerate(matching_tables):
        columns = list(table.columns)
        name_column = find_column(columns, ["업종"])
        rate_column = find_column(columns, ["등락률"])

        if not name_column or not rate_column:
            continue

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


def fetch_naver_industry_map() -> dict[str, dict[str, str]]:
    response = SESSION.get(
        NAVER_GROUP_URL,
        params={"type": "upjong"},
        timeout=30,
    )
    response.raise_for_status()
    response.encoding = (
        response.apparent_encoding
        or response.encoding
        or "euc-kr"
    )

    soup = BeautifulSoup(response.text, "html.parser")
    mapping: dict[str, dict[str, str]] = {}

    for link in soup.select('a[href*="sise_group_detail.naver"]'):
        name = clean_text(link.get_text(" ", strip=True))
        href = link.get("href", "")

        if not name or "type=upjong" not in href:
            continue

        match = re.search(r"[?&]no=(\d+)", href)

        if not match:
            continue

        mapping[normalize_name(name)] = {
            "name": name,
            "no": match.group(1),
            "url": urljoin(NAVER_GROUP_URL, href),
        }

    if not mapping:
        raise RuntimeError(
            "네이버 업종 목록에서 상세 페이지 주소를 찾지 못했습니다."
        )

    return mapping


def find_matching_industry(
    industry_name: str,
    mapping: dict[str, dict[str, str]],
) -> dict[str, str] | None:
    normalized = normalize_name(industry_name)

    if normalized in mapping:
        return mapping[normalized]

    # 괄호·공백·특수문자 차이를 제거한 뒤 포함 관계를 허용합니다.
    candidates: list[tuple[int, dict[str, str]]] = []

    for key, value in mapping.items():
        if normalized in key or key in normalized:
            score = abs(len(normalized) - len(key))
            candidates.append((score, value))

    if not candidates:
        return None

    candidates.sort(key=lambda item: item[0])
    return candidates[0][1]


def extract_stock_code(href: str) -> str:
    match = re.search(r"[?&]code=(\d{6})", href)
    return match.group(1) if match else ""


def parse_naver_company_rows(
    html: str,
) -> list[dict[str, Any]]:
    soup = BeautifulSoup(html, "html.parser")
    companies: list[dict[str, Any]] = []
    seen_codes: set[str] = set()

    for row in soup.select("table.type_5 tr, table.type_2 tr"):
        stock_link = row.select_one(
            'a[href*="/item/main.naver?code="], '
            'a[href*="item/main.naver?code="]'
        )

        if not stock_link:
            continue

        code = extract_stock_code(stock_link.get("href", ""))
        name = clean_text(stock_link.get_text(" ", strip=True))
        cells = [
            clean_text(cell.get_text(" ", strip=True))
            for cell in row.select("td")
        ]

        if not code or not name or code in seen_codes:
            continue

        # 네이버 업종 상세 표의 일반적 열:
        # 종목명, 현재가, 전일비, 등락률, 거래량, ...
        percent_candidates = [
            parse_number(value)
            for value in cells
            if "%" in value
        ]
        percent_candidates = [
            value
            for value in percent_candidates
            if value is not None and -100 <= value <= 100
        ]

        if not percent_candidates:
            continue

        change_rate = percent_candidates[0]

        numeric_cells = [
            parse_number(value)
            for value in cells
        ]
        numeric_cells = [
            value
            for value in numeric_cells
            if value is not None
        ]

        current_price = numeric_cells[0] if numeric_cells else None

        seen_codes.add(code)
        companies.append(
            {
                "name": name,
                "code": code,
                "currentPrice": current_price,
                "changeRate": round(float(change_rate), 2),
            }
        )

    if companies:
        return sorted(
            companies,
            key=lambda item: item["changeRate"],
            reverse=True,
        )

    # 표 클래스가 변경됐을 때 pandas 기반 예비 파싱
    try:
        tables = pd.read_html(StringIO(html))
    except ValueError:
        return []

    for raw_table in tables:
        table = raw_table.copy()
        table.columns = [
            flatten_column(column)
            for column in table.columns
        ]

        columns = list(table.columns)
        name_column = (
            find_column(columns, ["종목명"])
            or find_column(columns, ["종목"])
        )
        rate_column = find_column(columns, ["등락률"])
        price_column = (
            find_column(columns, ["현재가"])
            or find_column(columns, ["종가"])
        )

        if not name_column or not rate_column:
            continue

        for _, table_row in table.iterrows():
            name = clean_text(table_row.get(name_column))
            rate = parse_number(table_row.get(rate_column))
            price = (
                parse_number(table_row.get(price_column))
                if price_column
                else None
            )

            if (
                not name
                or name.lower() == "nan"
                or rate is None
            ):
                continue

            companies.append(
                {
                    "name": name,
                    "code": "",
                    "currentPrice": price,
                    "changeRate": round(rate, 2),
                }
            )

        if companies:
            break

    return sorted(
        companies,
        key=lambda item: item["changeRate"],
        reverse=True,
    )


def fetch_industry_companies(
    industry_name: str,
    industry_map: dict[str, dict[str, str]],
) -> dict[str, Any]:
    matched = find_matching_industry(
        industry_name,
        industry_map,
    )

    if not matched:
        return {
            "sourceIndustryName": None,
            "sourceUrl": None,
            "companies": [],
            "error": "같은 이름의 업종을 상세 데이터에서 찾지 못했습니다.",
        }

    response = SESSION.get(
        NAVER_GROUP_DETAIL_URL,
        params={
            "type": "upjong",
            "no": matched["no"],
        },
        timeout=30,
    )
    response.raise_for_status()
    response.encoding = (
        response.apparent_encoding
        or response.encoding
        or "euc-kr"
    )

    companies = parse_naver_company_rows(response.text)

    return {
        "sourceIndustryName": matched["name"],
        "sourceUrl": response.url,
        "companies": companies,
        "error": (
            None
            if companies
            else "업종 상세 페이지에서 기업 목록을 읽지 못했습니다."
        ),
    }


def make_detail_key(market: str, industry: str) -> str:
    return f"{market}::{industry}"


def build_payload() -> dict[str, Any]:
    html = fetch_hankyung_rendered_html()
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

    industry_map = fetch_naver_industry_map()
    detail_rows = []
    seen_detail_names: set[str] = set()

    for row in chart_rows:
        normalized = normalize_name(row["industry"])

        if normalized in seen_detail_names:
            continue

        seen_detail_names.add(normalized)
        detail_rows.append(row)

    industry_details: dict[str, dict[str, Any]] = {}

    for row in detail_rows:
        industry = row["industry"]
        market = row["market"]

        try:
            detail = fetch_industry_companies(
                industry,
                industry_map,
            )
        except Exception as exc:
            detail = {
                "sourceIndustryName": None,
                "sourceUrl": None,
                "companies": [],
                "error": f"{type(exc).__name__}: {exc}",
            }

        detail["industry"] = industry
        detail["market"] = market
        detail["industryChangeRate"] = row["changeRate"]
        detail["companyCount"] = len(detail["companies"])

        industry_details[
            make_detail_key(market, industry)
        ] = detail

        # 시장명이 달라도 같은 업종명을 클릭할 수 있도록 이름 키도 저장합니다.
        industry_details.setdefault(
            f"name::{normalize_name(industry)}",
            detail,
        )

        print(
            f"상세: {market} {industry} - "
            f"{len(detail['companies'])}개 기업"
        )

    return {
        "sourceName": "한국경제 업종등락",
        "sourceUrl": HANKYUNG_URL,
        "detailSourceName": "네이버 금융 업종별 시세",
        "detailSourceUrl": NAVER_GROUP_URL,
        "marketDate": market_date,
        "updatedAt": datetime.now(KST).strftime(
            "%Y-%m-%d %H:%M:%S KST"
        ),
        "strongestTop5": strongest,
        "weakestTop5": weakest,
        "chartRows": chart_rows,
        "allRows": rows,
        "industryDetails": industry_details,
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
