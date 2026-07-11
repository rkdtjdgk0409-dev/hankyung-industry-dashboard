from __future__ import annotations

import json
import re
import shutil
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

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

MARKETS = ("코스피", "코스닥")


def clean_text(value: Any) -> str:
    if value is None:
        return ""

    text = str(value).replace("\xa0", " ").strip()
    return re.sub(r"[ \t]+", " ", text)


def normalize_text(value: Any) -> str:
    return re.sub(
        r"[^0-9A-Za-z가-힣%+\-−＋]",
        "",
        clean_text(value),
    ).lower()


def normalize_name(value: Any) -> str:
    return re.sub(
        r"[^0-9A-Za-z가-힣]",
        "",
        clean_text(value),
    ).lower()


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


def parse_rate(
    text: Any,
    *,
    class_text: str = "",
) -> float | None:
    raw = clean_text(text)
    rate = parse_number(raw)

    if rate is None or not -40 <= rate <= 40:
        return None

    if not re.search(r"[+\-−＋]", raw):
        classes = class_text.lower()

        if any(
            hint in classes
            for hint in (
                "down",
                "fall",
                "minus",
                "negative",
                "blue",
                "하락",
            )
        ):
            rate = -abs(rate)
        elif any(
            hint in classes
            for hint in (
                "up",
                "rise",
                "plus",
                "positive",
                "red",
                "상승",
            )
        ):
            rate = abs(rate)

    return float(rate)


def build_driver() -> webdriver.Chrome:
    options = Options()
    options.add_argument("--headless=new")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-gpu")
    options.add_argument("--window-size=1920,5000")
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


def set_known_market(
    driver: webdriver.Chrome,
    market: str,
) -> None:
    """
    한국경제 업종등락 페이지는 최초 진입 시 코스피가 기본값입니다.
    Selenium이 선택 상태를 확실히 추적할 수 있도록 브라우저 안에
    현재 시장을 별도로 기록합니다.
    """
    driver.execute_script(
        "window.__hankyungDashboardMarket = arguments[0];",
        market,
    )


def get_known_market(
    driver: webdriver.Chrome,
) -> str:
    try:
        value = driver.execute_script(
            "return window.__hankyungDashboardMarket || '';"
        )
        return clean_text(value)
    except Exception:
        return ""


def wait_for_main_page(driver: webdriver.Chrome) -> None:
    def loaded(browser: webdriver.Chrome) -> bool:
        try:
            page_text = browser.find_element(
                By.TAG_NAME,
                "body",
            ).text
        except Exception:
            return False

        return (
            "업종등락" in page_text
            and "업종명" in page_text
            and "등락률" in page_text
            and "코스피" in page_text
            and "코스닥" in page_text
        )

    WebDriverWait(driver, 60).until(loaded)
    time.sleep(5)

    # 한국경제 업종등락의 최초 표시 시장은 코스피입니다.
    set_known_market(driver, "코스피")


def body_text(driver: webdriver.Chrome) -> str:
    return clean_text(
        driver.find_element(By.TAG_NAME, "body").text
    )


def extract_market_date(driver: webdriver.Chrome) -> str | None:
    text = body_text(driver)

    for pattern in (
        r"(\d{4}\.\d{2}\.\d{2})\s*장마감",
        r"(\d{4}\.\d{2}\.\d{2})\s*장중",
        r"(\d{4}-\d{2}-\d{2})\s*장마감",
    ):
        match = re.search(pattern, text)

        if match:
            return match.group(1).replace(".", "-")

    return None


def visible_elements(
    driver: webdriver.Chrome,
    by: str,
    selector: str,
) -> list[WebElement]:
    output = []

    for element in driver.find_elements(by, selector):
        try:
            if element.is_displayed():
                output.append(element)
        except StaleElementReferenceException:
            continue

    return output


def element_classes(element: WebElement) -> str:
    return clean_text(element.get_attribute("class") or "")


def click_element(
    driver: webdriver.Chrome,
    element: WebElement,
) -> None:
    driver.execute_script(
        "arguments[0].scrollIntoView({block:'center'});",
        element,
    )
    time.sleep(0.5)

    try:
        ActionChains(driver).move_to_element(element).pause(
            0.25
        ).click(element).perform()
    except (
        ElementClickInterceptedException,
        StaleElementReferenceException,
    ):
        driver.execute_script("arguments[0].click();", element)


def visible_industry_tables(
    driver: webdriver.Chrome,
) -> list[WebElement]:
    candidates = []

    for table in visible_elements(
        driver,
        By.TAG_NAME,
        "table",
    ):
        try:
            text = normalize_text(table.text)

            if (
                "업종" in text
                and "등락률" in text
                and len(table.find_elements(By.CSS_SELECTOR, "tr")) >= 3
            ):
                candidates.append(table)
        except StaleElementReferenceException:
            continue

    return candidates


def industry_table_signature(
    driver: webdriver.Chrome,
) -> str:
    tables = visible_industry_tables(driver)

    if not tables:
        return ""

    return normalize_text(tables[0].text)[:1000]


def market_tab_candidates(
    driver: webdriver.Chrome,
    market: str,
) -> list[tuple[int, WebElement]]:
    xpath = (
        "//*[normalize-space(text())="
        + repr(market).replace('"', "'")
        + "]"
    )

    # repr 결과를 XPath 문자열로 안전하게 다시 구성합니다.
    xpath = f"//*[normalize-space(text())='{market}']"

    candidates: list[tuple[int, WebElement]] = []
    used: set[str] = set()

    for element in visible_elements(
        driver,
        By.XPATH,
        xpath,
    ):
        try:
            target = element
            score = 0

            if element.tag_name.lower() in {
                "button",
                "a",
                "label",
            }:
                score += 8
            else:
                for parent_xpath in (
                    "./ancestor::button[1]",
                    "./ancestor::a[1]",
                    "./ancestor::*[@role='tab'][1]",
                ):
                    try:
                        parent = element.find_element(
                            By.XPATH,
                            parent_xpath,
                        )

                        if parent.is_displayed():
                            target = parent
                            score += 7
                            break
                    except Exception:
                        continue

            classes = element_classes(target).lower()
            role = (
                target.get_attribute("role") or ""
            ).lower()

            if role == "tab":
                score += 7

            if any(
                word in classes
                for word in (
                    "tab",
                    "active",
                    "selected",
                )
            ):
                score += 3

            try:
                parent_text = clean_text(
                    target.find_element(
                        By.XPATH,
                        "./parent::*",
                    ).text
                )

                if (
                    "코스피" in parent_text
                    and "코스닥" in parent_text
                    and len(parent_text) < 80
                ):
                    score += 8
            except Exception:
                pass

            if target.id in used:
                continue

            used.add(target.id)
            candidates.append((score, target))

        except StaleElementReferenceException:
            continue

    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates


def market_tab_selected(
    driver: webdriver.Chrome,
    market: str,
) -> bool:
    """
    aria-selected, data-state, class 등 일반적인 탭 선택 표시를 확인합니다.
    사이트가 속성을 제공하지 않는 경우에는 False를 반환합니다.
    """
    for _, element in market_tab_candidates(driver, market)[:5]:
        try:
            values = [
                element.get_attribute("aria-selected") or "",
                element.get_attribute("aria-current") or "",
                element.get_attribute("data-state") or "",
                element.get_attribute("class") or "",
            ]

            try:
                parent = element.find_element(
                    By.XPATH,
                    "./parent::*",
                )
                values.append(
                    parent.get_attribute("class") or ""
                )
                values.append(
                    parent.get_attribute("data-state") or ""
                )
            except Exception:
                pass

            joined = " ".join(values).lower()

            if (
                "true" in joined
                or "active" in joined
                or "selected" in joined
                or "current" in joined
                or re.search(r"(^|\s)on($|\s)", joined)
            ):
                return True

        except StaleElementReferenceException:
            continue

    return False


def activate_market(
    driver: webdriver.Chrome,
    market: str,
) -> None:
    """
    요청한 시장 탭으로 전환합니다.

    기존 오류:
    - 첫 화면에서 코스피가 이미 선택됨
    - 코스피를 다시 클릭
    - 표 내용이 바뀌지 않음
    - 15초 뒤 TimeoutException 발생

    수정:
    - 현재 시장을 기억하고 같은 시장이면 클릭하지 않음
    - 실제 시장 변경 시에만 표 시그니처 변경을 기다림
    """
    known_market = get_known_market(driver)

    if (
        known_market == market
        and visible_industry_tables(driver)
    ):
        print(
            f"{market} 탭은 이미 선택되어 있어 "
            "재클릭하지 않습니다."
        )
        return

    if (
        market_tab_selected(driver, market)
        and visible_industry_tables(driver)
    ):
        set_known_market(driver, market)
        print(
            f"{market} 탭의 선택 상태를 화면에서 확인했습니다."
        )
        return

    before = industry_table_signature(driver)
    candidates = market_tab_candidates(driver, market)

    if not candidates:
        raise RuntimeError(
            f"{market} 탭을 화면에서 찾지 못했습니다."
        )

    errors: list[str] = []

    for _, target in candidates[:6]:
        try:
            click_element(driver, target)

            def switched(browser: webdriver.Chrome) -> bool:
                current = industry_table_signature(browser)

                if not current:
                    return False

                if current != before:
                    return True

                return market_tab_selected(
                    browser,
                    market,
                )

            WebDriverWait(driver, 18).until(switched)
            time.sleep(2)

            set_known_market(driver, market)
            print(f"{market} 탭 전환 완료")
            return

        except Exception as exc:
            errors.append(
                f"{type(exc).__name__}: {exc}"
            )

    # 일반 클릭이 막힌 경우, 정확한 텍스트 요소를 JS로 직접 클릭합니다.
    try:
        exact_elements = visible_elements(
            driver,
            By.XPATH,
            f"//*[normalize-space(text())='{market}']",
        )

        for element in exact_elements:
            driver.execute_script(
                "arguments[0].click();",
                element,
            )
            time.sleep(3)

            current = industry_table_signature(driver)

            if (
                current
                and (
                    current != before
                    or market_tab_selected(driver, market)
                )
            ):
                set_known_market(driver, market)
                print(
                    f"{market} 탭을 JavaScript 클릭으로 전환했습니다."
                )
                return

    except Exception as exc:
        errors.append(
            f"JS 클릭 {type(exc).__name__}: {exc}"
        )

    raise RuntimeError(
        f"{market} 탭 전환 실패: "
        + " | ".join(errors[-3:])
    )


def table_headers(table: WebElement) -> list[str]:
    rows = table.find_elements(By.CSS_SELECTOR, "tr")

    for row in rows[:3]:
        cells = row.find_elements(By.CSS_SELECTOR, "th, td")
        texts = [
            normalize_text(cell.text)
            for cell in cells
        ]

        if "업종" in "".join(texts) and "등락률" in "".join(texts):
            return texts

    return []


def find_header_index(
    headers: list[str],
    *,
    exacts: tuple[str, ...],
    contains: tuple[str, ...],
) -> int | None:
    for index, header in enumerate(headers):
        if header in exacts:
            return index

    for index, header in enumerate(headers):
        if any(word in header for word in contains):
            return index

    return None


def parse_visible_industry_table(
    driver: webdriver.Chrome,
    market: str,
) -> list[dict[str, Any]]:
    tables = visible_industry_tables(driver)

    if not tables:
        raise RuntimeError(
            f"{market}에서 보이는 업종 표가 없습니다."
        )

    best_rows: list[dict[str, Any]] = []

    for table in tables:
        try:
            headers = table_headers(table)

            if not headers:
                continue

            name_index = find_header_index(
                headers,
                exacts=("업종명", "업종"),
                contains=("업종명",),
            )
            rate_index = find_header_index(
                headers,
                exacts=("등락률", "등락률%"),
                contains=("등락률",),
            )

            if name_index is None or rate_index is None:
                continue

            parsed: list[dict[str, Any]] = []
            seen: set[str] = set()

            for row in table.find_elements(
                By.CSS_SELECTOR,
                "tbody tr, tr",
            ):
                cells = row.find_elements(
                    By.CSS_SELECTOR,
                    "td",
                )

                if max(name_index, rate_index) >= len(cells):
                    continue

                name = clean_text(cells[name_index].text)
                rate_cell = cells[rate_index]
                rate = parse_rate(
                    rate_cell.text,
                    class_text=element_classes(rate_cell),
                )

                if (
                    not name
                    or normalize_name(name) in {
                        "업종",
                        "업종명",
                    }
                    or rate is None
                ):
                    continue

                normalized_name = normalize_name(name)

                if normalized_name in seen:
                    continue

                seen.add(normalized_name)
                parsed.append(
                    {
                        "industry": name,
                        "changeRate": round(rate, 2),
                        "market": market,
                    }
                )

            if len(parsed) > len(best_rows):
                best_rows = parsed

        except StaleElementReferenceException:
            continue

    if not best_rows:
        raise RuntimeError(
            f"{market} 화면에서 업종명과 등락률을 읽지 못했습니다."
        )

    print(
        f"{market} 화면 업종 수: {len(best_rows)}"
    )
    return best_rows


def find_industry_row(
    driver: webdriver.Chrome,
    industry: str,
) -> WebElement:
    normalized_target = normalize_name(industry)

    for table in visible_industry_tables(driver):
        for row in table.find_elements(
            By.CSS_SELECTOR,
            "tbody tr, tr",
        ):
            try:
                cells = row.find_elements(
                    By.CSS_SELECTOR,
                    "td",
                )

                if not cells:
                    continue

                cell_names = [
                    clean_text(cell.text)
                    for cell in cells
                ]

                if any(
                    normalize_name(name) == normalized_target
                    for name in cell_names
                ):
                    return row

            except StaleElementReferenceException:
                continue

    raise RuntimeError(
        f"현재 화면에서 {industry} 업종 행을 찾지 못했습니다."
    )


def click_industry_row(
    driver: webdriver.Chrome,
    row: WebElement,
    industry: str,
) -> None:
    targets: list[WebElement] = []

    for selector in (
        "a",
        "button",
        "[role='button']",
    ):
        for target in row.find_elements(
            By.CSS_SELECTOR,
            selector,
        ):
            try:
                if (
                    target.is_displayed()
                    and normalize_name(target.text)
                    == normalize_name(industry)
                ):
                    targets.append(target)
            except StaleElementReferenceException:
                continue

    targets.append(row)

    last_error = ""

    for target in targets:
        try:
            click_element(driver, target)
            time.sleep(3)
            return
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"

    raise RuntimeError(
        f"{industry} 업종 클릭 실패: {last_error}"
    )


def exact_six_digit_elements(
    driver: webdriver.Chrome,
) -> list[WebElement]:
    output = []

    for element in visible_elements(
        driver,
        By.XPATH,
        "//*[string-length(normalize-space(text()))=6]",
    ):
        try:
            text = clean_text(element.text)

            if re.fullmatch(r"\d{6}", text):
                output.append(element)
        except StaleElementReferenceException:
            continue

    return output


def percent_tokens(text: str) -> list[str]:
    return re.findall(
        r"[+\-−＋]?\s*\d+(?:\.\d+)?\s*%",
        text,
    )


def six_digit_tokens(text: str) -> list[str]:
    return re.findall(
        r"(?<!\d)\d{6}(?!\d)",
        text,
    )


def find_smallest_company_card(
    code_element: WebElement,
) -> WebElement | None:
    current = code_element

    for _ in range(9):
        try:
            current = current.find_element(
                By.XPATH,
                "./parent::*",
            )

            if not current.is_displayed():
                continue

            text = clean_text(current.text)

            if (
                not text
                or len(text) > 420
                or "%" not in text
            ):
                continue

            codes = set(six_digit_tokens(text))
            rates = percent_tokens(text)

            if (
                len(codes) == 1
                and len(rates) >= 1
            ):
                return current

        except StaleElementReferenceException:
            return None

    return None


def name_from_card_lines(
    lines: list[str],
    code: str,
) -> str:
    try:
        code_index = lines.index(code)
    except ValueError:
        code_index = -1

    candidates = (
        lines[:code_index]
        if code_index > 0
        else lines
    )

    for line in reversed(candidates):
        normalized = normalize_name(line)

        if (
            normalized
            and not re.fullmatch(r"\d+", normalized)
            and "%" not in line
            and not re.fullmatch(
                r"[▲▼△▽]?\s*[\d,.+\-]+",
                line,
            )
        ):
            return line

    return ""


def rate_from_card(
    card: WebElement,
) -> float | None:
    selectors = (
        "[class*='rate'], "
        "[class*='change'], "
        "[class*='percent'], "
        "[class*='fluct'], "
        "[class*='ratio']"
    )

    candidates: list[float] = []

    for element in card.find_elements(
        By.CSS_SELECTOR,
        selectors,
    ):
        try:
            if not element.is_displayed():
                continue

            text = clean_text(element.text)

            if "%" not in text:
                continue

            rate = parse_rate(
                text,
                class_text=element_classes(element),
            )

            if rate is not None:
                candidates.append(rate)

        except StaleElementReferenceException:
            continue

    if len(candidates) == 1:
        return candidates[0]

    text_rates = percent_tokens(clean_text(card.text))
    signed = [
        token
        for token in text_rates
        if re.search(r"[+\-−＋]", token)
    ]

    if len(signed) == 1:
        return parse_rate(signed[0])

    if len(text_rates) == 1:
        return parse_rate(text_rates[0])

    # 여러 퍼센트가 있는 카드에서는 class 힌트 후보의 마지막을 사용합니다.
    if candidates:
        return candidates[-1]

    return None


def price_from_card_lines(
    lines: list[str],
    code: str,
    rate: float,
) -> float | None:
    for line in lines:
        if (
            line == code
            or "%" in line
            or re.search(r"[▲▼△▽]", line)
        ):
            continue

        # 1,234 / 12,345.67 형태
        match = re.fullmatch(
            r"\s*(\d{1,3}(?:,\d{3})*(?:\.\d+)?)\s*",
            line,
        )

        if not match:
            continue

        value = parse_number(match.group(1))

        if value is not None and value > 0:
            return value

    return None


def parse_company_cards(
    driver: webdriver.Chrome,
) -> list[dict[str, Any]]:
    companies: list[dict[str, Any]] = []
    seen_codes: set[str] = set()

    for code_element in exact_six_digit_elements(driver):
        try:
            code = clean_text(code_element.text)

            if code in seen_codes:
                continue

            card = find_smallest_company_card(code_element)

            if card is None:
                continue

            raw_lines = [
                clean_text(line)
                for line in card.text.splitlines()
                if clean_text(line)
            ]

            name = name_from_card_lines(
                raw_lines,
                code,
            )
            rate = rate_from_card(card)

            if not name or rate is None:
                continue

            price = price_from_card_lines(
                raw_lines,
                code,
                rate,
            )

            seen_codes.add(code)
            companies.append(
                {
                    "name": name,
                    "code": code,
                    "currentPrice": price,
                    "changeRate": round(rate, 2),
                }
            )

        except StaleElementReferenceException:
            continue

    return sorted(
        companies,
        key=lambda item: item["changeRate"],
        reverse=True,
    )


def company_dataset_error(
    companies: list[dict[str, Any]],
) -> str | None:
    if len(companies) < 2:
        return "구성 기업을 2개 이상 읽지 못했습니다."

    codes = [
        company["code"]
        for company in companies
    ]

    if len(set(codes)) != len(codes):
        return "종목코드가 중복되었습니다."

    rates = [
        round(float(company["changeRate"]), 4)
        for company in companies
    ]
    counts = Counter(rates)
    most_common = counts.most_common(1)[0][1]

    if (
        len(companies) >= 8
        and most_common / len(companies) >= 0.80
    ):
        return (
            "기업 대부분의 등락률이 동일합니다. "
            "공통 영역을 잘못 읽은 것으로 판단됩니다."
        )

    return None


def wait_for_company_cards(
    driver: webdriver.Chrome,
    *,
    expected_minimum: int = 2,
) -> list[dict[str, Any]]:
    deadline = time.time() + 25
    best: list[dict[str, Any]] = []
    stable_count = 0
    previous_count = -1

    while time.time() < deadline:
        # 상세 영역의 지연 로딩을 위해 조금씩 아래로 이동합니다.
        driver.execute_script(
            "window.scrollBy(0, Math.max(450, window.innerHeight * 0.65));"
        )
        time.sleep(1)

        current = parse_company_cards(driver)

        if len(current) > len(best):
            best = current

        if len(best) == previous_count:
            stable_count += 1
        else:
            stable_count = 0
            previous_count = len(best)

        if (
            len(best) >= expected_minimum
            and stable_count >= 3
        ):
            break

    validation_error = company_dataset_error(best)

    if validation_error:
        raise RuntimeError(validation_error)

    return best


def detail_key(market: str, industry: str) -> str:
    return f"{market}::{industry}"


def return_to_industry_table(
    driver: webdriver.Chrome,
) -> None:
    # 상세가 페이지 내 확장형이면 업종 표는 그대로 남아 있으므로
    # 맨 위로 이동하는 것만으로 충분합니다.
    driver.execute_script("window.scrollTo(0, 0);")
    time.sleep(1)

    if visible_industry_tables(driver):
        return

    driver.get(HANKYUNG_URL)
    wait_for_main_page(driver)


def collect_industry_detail(
    driver: webdriver.Chrome,
    row: dict[str, Any],
) -> dict[str, Any]:
    market = row["market"]
    industry = row["industry"]

    activate_market(driver, market)
    industry_row = find_industry_row(driver, industry)
    click_industry_row(
        driver,
        industry_row,
        industry,
    )

    companies = wait_for_company_cards(driver)

    print(
        f"상세 완료: {market} {industry} "
        f"{len(companies)}개 기업, "
        f"{len(set(c['changeRate'] for c in companies))}개 등락률"
    )

    detail = {
        "sourceIndustryName": industry,
        "sourceUrl": driver.current_url,
        "companies": companies,
        "error": None,
        "industry": industry,
        "market": market,
        "industryChangeRate": row["changeRate"],
        "companyCount": len(companies),
    }

    return_to_industry_table(driver)
    return detail


def build_payload() -> dict[str, Any]:
    driver = build_driver()

    try:
        driver.get(HANKYUNG_URL)
        wait_for_main_page(driver)

        print(
            "초기 화면 시장:",
            get_known_market(driver),
        )

        market_date = extract_market_date(driver)

        all_rows: list[dict[str, Any]] = []

        for market in MARKETS:
            activate_market(driver, market)
            market_rows = parse_visible_industry_table(
                driver,
                market,
            )
            all_rows.extend(market_rows)

        if not all_rows:
            raise RuntimeError(
                "코스피·코스닥 업종 데이터를 가져오지 못했습니다."
            )

        strongest = sorted(
            all_rows,
            key=lambda item: item["changeRate"],
            reverse=True,
        )[:5]

        weakest = sorted(
            all_rows,
            key=lambda item: item["changeRate"],
        )[:5]

        chart_rows = sorted(
            strongest + weakest,
            key=lambda item: item["changeRate"],
            reverse=True,
        )

        detail_targets: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()

        for row in chart_rows:
            key = (row["market"], row["industry"])

            if key in seen:
                continue

            seen.add(key)
            detail_targets.append(row)

        details: dict[str, dict[str, Any]] = {}

        for index, row in enumerate(
            detail_targets,
            start=1,
        ):
            print(
                f"[{index}/{len(detail_targets)}] "
                f"{row['market']} {row['industry']} 상세 수집"
            )

            try:
                detail = collect_industry_detail(
                    driver,
                    row,
                )
            except Exception as exc:
                detail = {
                    "sourceIndustryName": row["industry"],
                    "sourceUrl": HANKYUNG_URL,
                    "companies": [],
                    "error": f"{type(exc).__name__}: {exc}",
                    "industry": row["industry"],
                    "market": row["market"],
                    "industryChangeRate": row["changeRate"],
                    "companyCount": 0,
                }

                print(
                    f"상세 실패: {row['market']} "
                    f"{row['industry']} - {detail['error']}"
                )

                return_to_industry_table(driver)

            details[
                detail_key(
                    row["market"],
                    row["industry"],
                )
            ] = detail

            details.setdefault(
                f"name::{normalize_name(row['industry'])}",
                detail,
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
            "allRows": all_rows,
            "industryDetails": details,
        }

    except TimeoutException as exc:
        raise RuntimeError(
            "한국경제 업종등락 화면 로딩 시간이 초과되었습니다."
        ) from exc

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

    print(
        f"업종 총 {len(payload['allRows'])}개 저장"
    )

    for key, detail in payload["industryDetails"].items():
        if key.startswith("name::"):
            continue

        print(
            f"{key}: {detail['companyCount']}개 기업"
        )

    print("data.json 생성 완료")


if __name__ == "__main__":
    main()
