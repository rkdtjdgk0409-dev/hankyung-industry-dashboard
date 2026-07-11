from __future__ import annotations

import json
from collections import Counter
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
from selenium.common.exceptions import (
    ElementClickInterceptedException,
    StaleElementReferenceException,
    TimeoutException,
)
from selenium.webdriver import ActionChains
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.remote.webelement import WebElement
from selenium.webdriver.support.ui import WebDriverWait


HANKYUNG_URL = "https://markets.hankyung.com/index-info/industry"
OUTPUT_PATH = Path("data.json")
KST = ZoneInfo("Asia/Seoul")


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


def xpath_literal(value: str) -> str:
    """문자열을 XPath 리터럴로 안전하게 변환합니다."""
    if "'" not in value:
        return f"'{value}'"

    if '"' not in value:
        return f'"{value}"'

    parts = value.split("'")
    return "concat(" + ", \"'\", ".join(
        f"'{part}'"
        for part in parts
    ) + ")"


def build_driver() -> webdriver.Chrome:
    options = Options()
    options.add_argument("--headless=new")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-gpu")
    options.add_argument("--window-size=1920,3200")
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


def load_hankyung_page(
    driver: webdriver.Chrome,
) -> str:
    driver.get(HANKYUNG_URL)

    try:
        wait_for_industry_data(driver)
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

    html = driver.page_source

    if "업종명" not in html or "등락률" not in html:
        raise RuntimeError(
            "브라우저 화면에는 접속했지만 업종 표가 완성되지 않았습니다."
        )

    return html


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


def extract_code_from_text_or_href(
    text: str,
    href: str,
) -> str:
    for source in (href, text):
        match = re.search(r"(?<!\d)(\d{6})(?!\d)", source)

        if match:
            return match.group(1)

    return ""


def find_company_name_column(
    columns: list[str],
) -> str | None:
    scored: list[tuple[int, str]] = []

    for column in columns:
        normalized = normalize_column(column)
        score = 0

        if normalized == "종목명":
            score = 100
        elif normalized == "기업명":
            score = 95
        elif normalized == "종목":
            score = 90
        elif "종목명" in normalized:
            score = 80
        elif "기업명" in normalized:
            score = 75

        if score:
            scored.append((score, column))

    if not scored:
        return None

    scored.sort(reverse=True)
    return scored[0][1]


def find_company_rate_column(
    columns: list[str],
) -> str | None:
    """
    기업 표의 실제 등락률 열만 선택합니다.

    '52주 등락률', '업종 등락률' 등 다른 퍼센트 열보다
    정확히 '등락률'인 열을 우선합니다.
    """
    scored: list[tuple[int, str]] = []

    for column in columns:
        normalized = normalize_column(column)
        score = 0

        if normalized in {
            "등락률",
            "등락률(%)",
            "등락률%",
            "등락률％",
        }:
            score = 100
        elif (
            "등락률" in normalized
            and "52주" not in normalized
            and "업종" not in normalized
            and "누적" not in normalized
        ):
            score = 80

        if score:
            scored.append((score, column))

    if not scored:
        return None

    scored.sort(reverse=True)
    return scored[0][1]


def find_company_price_column(
    columns: list[str],
) -> str | None:
    for target in ("현재가", "종가"):
        for column in columns:
            normalized = normalize_column(column)

            if normalized == target:
                return column

    for column in columns:
        normalized = normalize_column(column)

        if "현재가" in normalized or "종가" in normalized:
            return column

    return None


def parse_rate_value(
    value: Any,
    *,
    element_class: str = "",
) -> float | None:
    text = clean_text(value)
    rate = parse_number(text)

    if rate is None:
        return None

    # 텍스트에 부호가 없고 색상/클래스에 방향이 있는 경우 보완합니다.
    if not re.search(r"[+\-−＋]", text):
        class_text = element_class.lower()

        down_hints = (
            "down",
            "fall",
            "minus",
            "negative",
            "blue",
            "하락",
        )
        up_hints = (
            "up",
            "rise",
            "plus",
            "positive",
            "red",
            "상승",
        )

        if any(hint in class_text for hint in down_hints):
            rate = -abs(rate)
        elif any(hint in class_text for hint in up_hints):
            rate = abs(rate)

    if not -40 <= rate <= 40:
        return None

    return float(rate)


def build_code_map_from_table(
    table_html: str,
) -> dict[str, str]:
    soup = BeautifulSoup(table_html, "html.parser")
    code_map: dict[str, str] = {}

    for row in soup.select("tr"):
        for link in row.select("a[href]"):
            name = clean_text(link.get_text(" ", strip=True))
            href = link.get("href", "")
            code = extract_code_from_text_or_href(
                clean_text(row.get_text(" ", strip=True)),
                href,
            )

            if name and code:
                code_map.setdefault(normalize_name(name), code)

    return code_map


def dataframe_to_companies(
    dataframe: pd.DataFrame,
    *,
    code_map: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    table = dataframe.copy()
    table.columns = [
        flatten_column(column)
        for column in table.columns
    ]

    columns = list(table.columns)
    name_column = find_company_name_column(columns)
    rate_column = find_company_rate_column(columns)
    price_column = find_company_price_column(columns)

    if not name_column or not rate_column:
        return []

    code_map = code_map or {}
    companies: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    for _, row in table.iterrows():
        name = clean_text(row.get(name_column))
        raw_rate = row.get(rate_column)
        rate = parse_rate_value(raw_rate)

        if (
            not name
            or name.lower() == "nan"
            or name in {"종목명", "기업명", "종목"}
            or rate is None
        ):
            continue

        code = code_map.get(normalize_name(name), "")
        current_price = (
            parse_number(row.get(price_column))
            if price_column
            else None
        )

        key = (code, name)

        if key in seen:
            continue

        seen.add(key)
        companies.append(
            {
                "name": name,
                "code": code,
                "currentPrice": current_price,
                "changeRate": round(rate, 2),
            }
        )

    return sorted(
        companies,
        key=lambda item: item["changeRate"],
        reverse=True,
    )


def parse_company_table_html(
    table_html: str,
) -> list[dict[str, Any]]:
    """
    pandas가 rowspan/colspan을 정리한 결과에서
    실제 '등락률' 열을 읽습니다.

    기존처럼 th 인덱스와 td 인덱스를 수동으로 맞추지 않으므로
    한 칸씩 밀려 엉뚱한 퍼센트를 읽는 문제를 막습니다.
    """
    try:
        dataframes = pd.read_html(StringIO(table_html))
    except ValueError:
        return []

    code_map = build_code_map_from_table(table_html)
    best: list[dict[str, Any]] = []

    for dataframe in dataframes:
        companies = dataframe_to_companies(
            dataframe,
            code_map=code_map,
        )

        if company_dataset_score(companies) > company_dataset_score(best):
            best = companies

    return best


def company_dataset_validation_error(
    companies: list[dict[str, Any]],
) -> str | None:
    if len(companies) < 2:
        return "기업 수가 2개 미만입니다."

    names = [
        normalize_name(company.get("name", ""))
        for company in companies
    ]

    if len(set(names)) < max(2, len(companies) // 2):
        return "기업명이 과도하게 중복됩니다."

    rates = []

    for company in companies:
        rate = company.get("changeRate")

        if not isinstance(rate, (int, float)):
            return "숫자가 아닌 등락률이 있습니다."

        if not -40 <= float(rate) <= 40:
            return "허용 범위를 벗어난 등락률이 있습니다."

        rates.append(round(float(rate), 4))

    counts = Counter(rates)
    most_common_count = counts.most_common(1)[0][1]

    # 스크린샷처럼 35개 기업이 모두 -8.3%인 데이터는
    # 기업별 값이 아니라 상위 컨테이너의 공통 값이 복제된 것입니다.
    if (
        len(companies) >= 8
        and most_common_count / len(companies) >= 0.80
        and len(counts) <= 3
    ):
        return (
            "대부분의 기업 등락률이 동일합니다. "
            "기업별 열이 아닌 공통 퍼센트를 읽은 것으로 판단됩니다."
        )

    return None


def company_dataset_score(
    companies: list[dict[str, Any]],
) -> float:
    if not companies:
        return -1

    validation_error = company_dataset_validation_error(companies)

    if validation_error:
        return -1

    rates = [
        round(float(company["changeRate"]), 4)
        for company in companies
    ]

    distinct_ratio = len(set(rates)) / len(rates)
    code_count = sum(
        1
        for company in companies
        if company.get("code")
    )

    return (
        len(companies) * 10
        + distinct_ratio * 20
        + code_count * 0.1
    )


def parse_company_tables_from_html(
    html: str,
) -> list[dict[str, Any]]:
    soup = BeautifulSoup(html, "html.parser")
    candidates: list[list[dict[str, Any]]] = []

    for table in soup.find_all("table"):
        table_text = normalize_column(
            table.get_text(" ", strip=True)
        )

        if (
            "등락률" not in table_text
            or (
                "종목명" not in table_text
                and "기업명" not in table_text
                and "종목" not in table_text
            )
        ):
            continue

        companies = parse_company_table_html(str(table))

        if companies:
            candidates.append(companies)

    if not candidates:
        return []

    return max(
        candidates,
        key=company_dataset_score,
    )


def parse_visible_company_tables(
    driver: webdriver.Chrome,
) -> list[dict[str, Any]]:
    candidates: list[list[dict[str, Any]]] = []

    for table in driver.find_elements(By.TAG_NAME, "table"):
        try:
            if not table.is_displayed():
                continue

            table_text = normalize_column(table.text)

            if (
                "등락률" not in table_text
                or (
                    "종목명" not in table_text
                    and "기업명" not in table_text
                    and "종목" not in table_text
                )
            ):
                continue

            outer_html = table.get_attribute("outerHTML")
            companies = parse_company_table_html(outer_html)

            if companies:
                candidates.append(companies)

        except StaleElementReferenceException:
            continue

    if not candidates:
        return []

    best = max(candidates, key=company_dataset_score)

    if company_dataset_score(best) < 0:
        return []

    return best


def parse_role_grid(
    grid: WebElement,
) -> list[dict[str, Any]]:
    try:
        headers = grid.find_elements(
            By.CSS_SELECTOR,
            "[role='columnheader']",
        )
        header_texts = [
            normalize_column(header.text)
            for header in headers
            if header.is_displayed()
        ]

        name_index = None
        rate_index = None
        price_index = None

        for index, header in enumerate(header_texts):
            if (
                name_index is None
                and header in {"종목명", "기업명", "종목"}
            ):
                name_index = index

            if (
                rate_index is None
                and (
                    header == "등락률"
                    or header.startswith("등락률(")
                )
            ):
                rate_index = index

            if (
                price_index is None
                and header in {"현재가", "종가"}
            ):
                price_index = index

        if name_index is None or rate_index is None:
            return []

        companies: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()

        for row in grid.find_elements(
            By.CSS_SELECTOR,
            "[role='row']",
        ):
            cells = row.find_elements(
                By.CSS_SELECTOR,
                "[role='cell'], "
                "[role='gridcell'], "
                "[role='rowheader']",
            )

            cells = [
                cell
                for cell in cells
                if cell.is_displayed()
            ]

            if max(name_index, rate_index) >= len(cells):
                continue

            name = clean_text(cells[name_index].text)
            rate_cell = cells[rate_index]
            rate = parse_rate_value(
                rate_cell.text,
                element_class=(
                    rate_cell.get_attribute("class") or ""
                ),
            )

            if not name or rate is None:
                continue

            href = ""

            try:
                link = cells[name_index].find_element(
                    By.CSS_SELECTOR,
                    "a[href]",
                )
                href = link.get_attribute("href") or ""
            except Exception:
                pass

            code = extract_code_from_text_or_href(
                clean_text(row.text),
                href,
            )

            current_price = None

            if (
                price_index is not None
                and price_index < len(cells)
            ):
                current_price = parse_number(
                    cells[price_index].text
                )

            key = (code, name)

            if key in seen:
                continue

            seen.add(key)
            companies.append(
                {
                    "name": name,
                    "code": code,
                    "currentPrice": current_price,
                    "changeRate": round(rate, 2),
                }
            )

        return sorted(
            companies,
            key=lambda item: item["changeRate"],
            reverse=True,
        )

    except StaleElementReferenceException:
        return []


def parse_visible_role_grids(
    driver: webdriver.Chrome,
) -> list[dict[str, Any]]:
    candidates: list[list[dict[str, Any]]] = []

    for grid in driver.find_elements(
        By.CSS_SELECTOR,
        "[role='table'], [role='grid']",
    ):
        try:
            if not grid.is_displayed():
                continue

            companies = parse_role_grid(grid)

            if companies:
                candidates.append(companies)

        except StaleElementReferenceException:
            continue

    if not candidates:
        return []

    best = max(candidates, key=company_dataset_score)

    if company_dataset_score(best) < 0:
        return []

    return best


def rate_from_container(
    container: WebElement,
) -> float | None:
    """
    행 내부에서 등락률로 보이는 요소만 선택합니다.

    상위 카드 전체에 있는 마지막 퍼센트를 무조건 사용하는
    기존 방식은 제거했습니다.
    """
    selector = (
        "[class*='rate'], "
        "[class*='change'], "
        "[class*='fluct'], "
        "[class*='percent'], "
        "[class*='ratio'], "
        "[data-field*='rate'], "
        "[data-column*='rate']"
    )

    hinted_rates: list[float] = []

    for element in container.find_elements(
        By.CSS_SELECTOR,
        selector,
    ):
        try:
            if not element.is_displayed():
                continue

            text = clean_text(element.text)

            if "%" not in text:
                continue

            rate = parse_rate_value(
                text,
                element_class=(
                    element.get_attribute("class") or ""
                ),
            )

            if rate is not None:
                hinted_rates.append(rate)

        except StaleElementReferenceException:
            continue

    if len(hinted_rates) == 1:
        return hinted_rates[0]

    row_text = clean_text(container.text)
    percent_tokens = re.findall(
        r"[+\-−＋]?\s*\d+(?:\.\d+)?\s*%",
        row_text,
    )

    signed_tokens = [
        token
        for token in percent_tokens
        if re.search(r"[+\-−＋]", token)
    ]

    if len(signed_tokens) == 1:
        return parse_rate_value(signed_tokens[0])

    if len(percent_tokens) == 1:
        return parse_rate_value(percent_tokens[0])

    return None


def find_smallest_company_row(
    link: WebElement,
) -> tuple[WebElement, float] | None:
    """
    기업 링크에서 위로 올라가며 가장 작은 행 컨테이너를 찾습니다.

    여러 기업을 한꺼번에 포함하는 상위 div는 제외합니다.
    """
    current = link

    for _ in range(8):
        try:
            current = current.find_element(
                By.XPATH,
                "./parent::*",
            )

            if not current.is_displayed():
                continue

            links = current.find_elements(
                By.CSS_SELECTOR,
                "a[href]",
            )

            company_like_links = [
                candidate
                for candidate in links
                if candidate.is_displayed()
                and clean_text(candidate.text)
            ]

            if len(company_like_links) > 2:
                continue

            row_text = clean_text(current.text)

            if (
                not row_text
                or len(row_text) > 500
                or "%" not in row_text
            ):
                continue

            rate = rate_from_container(current)

            if rate is not None:
                return current, rate

        except StaleElementReferenceException:
            return None

    return None


def parse_company_rows_from_visible_links(
    driver: webdriver.Chrome,
) -> list[dict[str, Any]]:
    """
    table/role-grid가 아닌 div 기반 화면용 최후의 예비 파서입니다.

    행별 등락률을 명확히 찾지 못하면 데이터를 만들지 않습니다.
    """
    companies: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    links = driver.find_elements(
        By.XPATH,
        "//a[contains(@href, '/equities/') "
        "or contains(@href, '/stock/') "
        "or contains(@href, 'code=')]",
    )

    for link in links:
        try:
            if not link.is_displayed():
                continue

            name = clean_text(link.text)

            if not name:
                continue

            row_result = find_smallest_company_row(link)

            if row_result is None:
                continue

            container, rate = row_result
            href = link.get_attribute("href") or ""
            code = extract_code_from_text_or_href(
                clean_text(container.text),
                href,
            )

            current_price = None

            price_selectors = (
                "[class*='price'], "
                "[class*='current'], "
                "[data-field*='price']"
            )

            for price_element in container.find_elements(
                By.CSS_SELECTOR,
                price_selectors,
            ):
                candidate_price = parse_number(
                    price_element.text
                )

                if (
                    candidate_price is not None
                    and candidate_price > 0
                ):
                    current_price = candidate_price
                    break

            key = (code, name)

            if key in seen:
                continue

            seen.add(key)
            companies.append(
                {
                    "name": name,
                    "code": code,
                    "currentPrice": current_price,
                    "changeRate": round(rate, 2),
                }
            )

        except StaleElementReferenceException:
            continue

    companies = sorted(
        companies,
        key=lambda item: item["changeRate"],
        reverse=True,
    )

    validation_error = company_dataset_validation_error(
        companies
    )

    if validation_error:
        print(
            "기업 링크 예비 파서 결과 폐기:",
            validation_error,
        )
        return []

    return companies


def company_rows_visible(
    driver: webdriver.Chrome,
) -> list[dict[str, Any]]:
    parsers = (
        ("HTML table", parse_visible_company_tables),
        ("role grid", parse_visible_role_grids),
        ("link fallback", parse_company_rows_from_visible_links),
    )

    for parser_name, parser in parsers:
        companies = parser(driver)

        if not companies:
            continue

        validation_error = company_dataset_validation_error(
            companies
        )

        if validation_error:
            print(
                f"{parser_name} 결과 폐기: "
                f"{validation_error}"
            )
            continue

        distinct_rates = len(
            {
                company["changeRate"]
                for company in companies
            }
        )

        print(
            f"{parser_name} 파서 성공: "
            f"{len(companies)}개 기업, "
            f"{distinct_rates}개 서로 다른 등락률"
        )

        return companies

    return []

def candidate_click_targets(
    driver: webdriver.Chrome,
    industry: str,
    market: str,
) -> list[tuple[int, WebElement]]:
    literal = xpath_literal(industry)
    text_elements = driver.find_elements(
        By.XPATH,
        f"//*[normalize-space(.)={literal}]",
    )

    candidates: list[tuple[int, WebElement]] = []
    used_ids: set[str] = set()

    for element in text_elements:
        try:
            if not element.is_displayed():
                continue

            score = 0
            target = element

            tag_name = element.tag_name.lower()

            if tag_name in {"a", "button"}:
                score += 5
            else:
                for xpath in (
                    "./ancestor::button[1]",
                    "./ancestor::a[1]",
                    "./ancestor::tr[1]",
                    "./ancestor::*[@role='button'][1]",
                ):
                    try:
                        ancestor = element.find_element(
                            By.XPATH,
                            xpath,
                        )

                        if ancestor.is_displayed():
                            target = ancestor
                            break
                    except Exception:
                        continue

            try:
                table = element.find_element(
                    By.XPATH,
                    "./ancestor::table[1]",
                )
                table_text = clean_text(table.text)

                if market in table_text:
                    score += 6
            except Exception:
                pass

            target_text = clean_text(target.text)

            if industry in target_text:
                score += 3

            if target.tag_name.lower() == "tr":
                score += 2

            unique_id = target.id

            if unique_id in used_ids:
                continue

            used_ids.add(unique_id)
            candidates.append((score, target))

        except (
            StaleElementReferenceException,
            AttributeError,
        ):
            continue

    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates


def click_target(
    driver: webdriver.Chrome,
    target: WebElement,
) -> None:
    driver.execute_script(
        "arguments[0].scrollIntoView({block:'center'});",
        target,
    )
    time.sleep(0.7)

    try:
        ActionChains(driver).move_to_element(target).pause(
            0.4
        ).click(target).perform()
    except (
        ElementClickInterceptedException,
        StaleElementReferenceException,
    ):
        driver.execute_script("arguments[0].click();", target)


def wait_for_company_detail(
    driver: webdriver.Chrome,
    before_handles: set[str],
) -> list[dict[str, Any]]:
    deadline = time.time() + 15

    while time.time() < deadline:
        current_handles = set(driver.window_handles)
        new_handles = current_handles - before_handles

        if new_handles:
            driver.switch_to.window(next(iter(new_handles)))

        companies = company_rows_visible(driver)

        if companies:
            return companies

        time.sleep(0.8)

    return []


def close_detail_or_restore(
    driver: webdriver.Chrome,
    original_handle: str,
) -> None:
    if driver.current_window_handle != original_handle:
        driver.close()
        driver.switch_to.window(original_handle)
        return

    close_selectors = [
        "button[aria-label*='닫기']",
        "button[title*='닫기']",
        "[role='dialog'] button",
        ".modal button",
        ".popup button",
    ]

    for selector in close_selectors:
        for button in driver.find_elements(
            By.CSS_SELECTOR,
            selector,
        ):
            try:
                if not button.is_displayed():
                    continue

                text = clean_text(button.text)
                aria = clean_text(
                    button.get_attribute("aria-label")
                )

                if (
                    "닫기" in text
                    or "닫기" in aria
                    or text in {"×", "X", "x"}
                ):
                    driver.execute_script(
                        "arguments[0].click();",
                        button,
                    )
                    time.sleep(1)
                    return
            except Exception:
                continue

    driver.get(HANKYUNG_URL)
    wait_for_industry_data(driver)


def scrape_hankyung_industry_detail(
    driver: webdriver.Chrome,
    industry: str,
    market: str,
) -> dict[str, Any]:
    original_handle = driver.current_window_handle
    before_handles = set(driver.window_handles)
    candidates = candidate_click_targets(
        driver,
        industry,
        market,
    )

    if not candidates:
        return {
            "sourceIndustryName": industry,
            "sourceUrl": HANKYUNG_URL,
            "companies": [],
            "error": "한국경제 화면에서 클릭할 업종 행을 찾지 못했습니다.",
        }

    last_error = ""

    for _, target in candidates[:5]:
        try:
            click_target(driver, target)
            companies = wait_for_company_detail(
                driver,
                before_handles,
            )

            if companies:
                validation_error = (
                    company_dataset_validation_error(
                        companies
                    )
                )

                if validation_error:
                    last_error = (
                        "기업 상세 데이터 검증 실패: "
                        + validation_error
                    )
                else:
                    source_url = driver.current_url

                    close_detail_or_restore(
                        driver,
                        original_handle,
                    )

                    return {
                        "sourceIndustryName": industry,
                        "sourceUrl": source_url,
                        "companies": companies,
                        "error": None,
                    }

            last_error = (
                "업종을 클릭했지만 기업 상세 표가 나타나지 않았습니다."
            )

        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"

        try:
            close_detail_or_restore(
                driver,
                original_handle,
            )
        except Exception:
            driver.get(HANKYUNG_URL)
            wait_for_industry_data(driver)

        before_handles = set(driver.window_handles)
        candidates = candidate_click_targets(
            driver,
            industry,
            market,
        )

    return {
        "sourceIndustryName": industry,
        "sourceUrl": HANKYUNG_URL,
        "companies": [],
        "error": last_error or "기업 상세 데이터를 읽지 못했습니다.",
    }


def make_detail_key(market: str, industry: str) -> str:
    return f"{market}::{industry}"


def build_payload() -> dict[str, Any]:
    driver = build_driver()

    try:
        html = load_hankyung_page(driver)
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

        detail_rows: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()

        for row in chart_rows:
            key = (row["market"], row["industry"])

            if key in seen:
                continue

            seen.add(key)
            detail_rows.append(row)

        industry_details: dict[str, dict[str, Any]] = {}

        for index, row in enumerate(detail_rows, start=1):
            market = row["market"]
            industry = row["industry"]

            print(
                f"[{index}/{len(detail_rows)}] "
                f"한국경제 상세 수집: {market} {industry}"
            )

            detail = scrape_hankyung_industry_detail(
                driver,
                industry,
                market,
            )

            detail["industry"] = industry
            detail["market"] = market
            detail["industryChangeRate"] = row["changeRate"]
            detail["companyCount"] = len(
                detail["companies"]
            )

            industry_details[
                make_detail_key(market, industry)
            ] = detail

            industry_details.setdefault(
                f"name::{normalize_name(industry)}",
                detail,
            )

            print(
                f"완료: {market} {industry} - "
                f"{detail['companyCount']}개 기업"
            )

        return {
            "sourceName": "한국경제 업종등락",
            "sourceUrl": HANKYUNG_URL,
            "detailSourceName": "한국경제 업종 구성 기업",
            "detailSourceUrl": HANKYUNG_URL,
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

    finally:
        driver.quit()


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
        "상세 데이터가 있는 업종:",
        sum(
            1
            for key, detail in payload[
                "industryDetails"
            ].items()
            if not key.startswith("name::")
            and detail.get("companyCount", 0) > 0
        ),
    )
    print("data.json 생성 완료")


if __name__ == "__main__":
    main()
