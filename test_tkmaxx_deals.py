"""Unit tests for the TK Maxx deals scraper. No network access is needed."""

import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import pandas as pd
import requests

from tkmaxx_deals import (
    DealFilters,
    Product,
    compute_discount,
    create_session,
    find_best_deals_by_brand,
    main,
    product_from_bloomreach_doc,
    rank_favourites_first,
    select_products_for_export,
    write_products,
)


def make_doc(pid: str, **overrides: Any) -> dict[str, Any]:
    """Build a minimal Bloomreach document."""
    return {"pid": pid, "title": f"Item {pid}", "brand": "B", "price": 5.0, "rrp": 10.0} | overrides


def http_error(status: int) -> requests.HTTPError:
    """Build the error that raise_for_status raises for a status code."""
    response = requests.Response()
    response.status_code = status
    return requests.HTTPError(f"{status} error", response=response)


class PriceParsingTests(unittest.TestCase):
    """Prices and discounts read from API documents."""

    def test_compute_discount(self) -> None:
        self.assertEqual(compute_discount(39.99, 100.0), 60.01)
        self.assertIsNone(compute_discount(None, 100.0))
        self.assertIsNone(compute_discount(10.0, None))
        self.assertIsNone(compute_discount(10.0, 0.0))

    def test_product_from_bloomreach_doc(self) -> None:
        product = product_from_bloomreach_doc(
            {
                "pid": "13028706",
                "title": "Black GG1081S 001 Oversized Sunglasses",
                "brand": "Gucci",
                "price": 99.99,
                "rrp": 350.0,
                "percent_saving": 71,
                "url": "/women/sunglasses/p/13028706",
                "stock": 1421,
                "sizes": ["g,0016,0010,nosize,nosize"],
                "mh_dept_name": "Department: 013 SUNGLASSES & OPTICALS",
                "mh_class_name": "Class: 80 GOLD LABEL",
                "thumb_image": "https://example.com/product.jpg",
            },
            source_query="gucci",
        )

        self.assertIsNotNone(product)
        assert product is not None
        self.assertEqual(product.brand, "Gucci")
        self.assertEqual(product.sale_price, 99.99)
        self.assertEqual(product.original_price, 350.0)
        self.assertEqual(product.discount_pct, 71)
        self.assertEqual(product.department, "013 SUNGLASSES & OPTICALS")
        self.assertEqual(product.product_class, "80 GOLD LABEL")
        self.assertEqual(product.sizes, "ONE SIZE")
        self.assertEqual(product.price_basis, "rrp")
        self.assertEqual(
            product.url,
            "https://www.tkmaxx.com/uk/en/women/sunglasses/p/13028706",
        )


    def test_clearance_item_uses_was_price(self) -> None:
        product = product_from_bloomreach_doc(
            make_doc("1", price=14.0, rrp=0.0, was_price=24.99, percent_saving=0.0),
            source_query="clearance",
        )

        assert product is not None
        self.assertEqual(product.original_price, 24.99)
        self.assertEqual(product.discount_pct, 43.98)
        self.assertEqual(product.price_basis, "was")

    def test_rrp_is_preferred_over_was_price(self) -> None:
        product = product_from_bloomreach_doc(
            make_doc("1", price=20.0, rrp=100.0, was_price=40.0, percent_saving=80.0),
            source_query="q",
        )

        assert product is not None
        self.assertEqual(product.original_price, 100.0)
        self.assertEqual(product.discount_pct, 80.0)

    def test_no_usable_original_price(self) -> None:
        for was_price in (None, 0.0, 14.0):
            with self.subTest(was_price=was_price):
                product = product_from_bloomreach_doc(
                    make_doc("1", price=14.0, rrp=0.0, was_price=was_price, percent_saving=0.0),
                    source_query="q",
                )

                assert product is not None
                self.assertIsNone(product.original_price)
                self.assertIsNone(product.price_basis)
                self.assertIsNone(product.discount_pct)


class FailureHandlingTests(unittest.TestCase):
    """Errors must not discard products that were already found."""

    def run_main(self, pages: list[Any], *queries: str) -> tuple[int, str | None]:
        """Run main with fake API pages and return its exit code and CSV output."""
        args = ["--rows-per-page", "1", "--max-pages", "0", "--request-delay", "0"]
        for query in queries:
            args += ["--query", query]
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "out.csv"
            with mock.patch("tkmaxx_deals.fetch_bloomreach_page", side_effect=pages):
                code = main([*args, "--output", str(output)])
            return code, output.read_text(encoding="utf-8") if output.exists() else None

    @staticmethod
    def page(pid: str, total: int) -> dict[str, Any]:
        """Build a one-product API page."""
        return {"response": {"numFound": total, "docs": [make_doc(pid)]}}

    def test_failed_query_keeps_other_results(self) -> None:
        code, text = self.run_main(
            [self.page("1", 1), http_error(503), self.page("3", 1)], "a", "b", "c"
        )

        self.assertEqual(code, 1)
        assert text is not None
        self.assertIn("Item 1", text)
        self.assertIn("Item 3", text)

    def test_failed_page_keeps_earlier_pages(self) -> None:
        code, text = self.run_main([self.page("1", 5), requests.ConnectionError("down")], "a")

        self.assertEqual(code, 1)
        assert text is not None
        self.assertIn("Item 1", text)

    def test_paging_limit_is_not_a_failure(self) -> None:
        code, text = self.run_main([self.page("1", 5), http_error(400)], "a")

        self.assertEqual(code, 0)
        assert text is not None
        self.assertIn("Item 1", text)

    def test_bad_request_on_first_page_is_a_failure(self) -> None:
        code, text = self.run_main([http_error(400)], "a")

        self.assertEqual(code, 1)
        self.assertIsNone(text)

    def test_session_retries_temporary_errors(self) -> None:
        retries = create_session().get_adapter("https://core.dxpapi.com/").max_retries

        self.assertEqual(retries.total, 3)
        self.assertIn(503, retries.status_forcelist)
        self.assertNotIn(400, retries.status_forcelist)


class FilterTests(unittest.TestCase):
    """Filters and favourite brands."""

    @staticmethod
    def product(**overrides: Any) -> Product:
        """Build a product from an API document."""
        doc = make_doc("1", url="/men/shoes/p/1", sizes=["g,0002,0008,universal,m"]) | overrides
        product = product_from_bloomreach_doc(doc, source_query="q")
        assert product is not None
        return product

    def check(self, filters: DealFilters, expected: bool, **overrides: Any) -> None:
        """Assert whether a product passes the filters."""
        with self.subTest(filters=filters, **overrides):
            self.assertIs(filters.matches(self.product(**overrides)), expected)

    def test_section(self) -> None:
        self.check(DealFilters(section="men"), True)
        self.check(DealFilters(section="men"), True, url="/mens-gold-label/x/p/1")
        self.check(DealFilters(section="men"), False, url="/women/shoes/p/1")
        self.check(DealFilters(section="women"), True, url="/made-for-all/x/p/1")

    def test_brand_ignores_case_and_punctuation(self) -> None:
        self.check(DealFilters(brands=["nn07"]), True, brand="NN 07")
        self.check(DealFilters(brands=["Samsøe Samsøe"]), True, brand="Samsoe Samsoe")
        self.check(DealFilters(brands=["Calvin Klein"]), False, brand="Calvin Klein Golf")

    def test_size(self) -> None:
        waist = ["g,0003,0040,waist,w32 r"]
        self.check(DealFilters(sizes=["s", "m"]), True)
        self.check(DealFilters(sizes=["l"]), False)
        self.check(DealFilters(sizes=["w32"]), True, sizes=waist)
        self.check(DealFilters(sizes=["w32 l"]), False, sizes=waist)
        self.check(DealFilters(sizes=["9"]), False, sizes=["g,0007,0025,shoes,9.5"])
        self.check(DealFilters(sizes=["5"]), False, sizes=["g,0011,0014,kids,5 yrs"])
        self.check(DealFilters(sizes=["l"]), True, sizes=["g,0016,0010,nosize,nosize"])
        self.check(DealFilters(sizes=["l"]), False, sizes=[])

    def test_exclude_matches_word_starts(self) -> None:
        self.check(DealFilters(exclude=["check"]), False, title="Blue Checkered Shirt")
        self.check(DealFilters(exclude=["art"]), True, title="Smart Shirt")

    def test_price_and_discount_limits(self) -> None:
        self.check(DealFilters(max_price=5, min_discount=50), True)
        self.check(DealFilters(max_price=4.99), False)
        self.check(DealFilters(min_discount=50.1), False)
        self.check(DealFilters(max_price=100), False, price=None)
        self.check(DealFilters(min_discount=0), False, rrp=0)

    def test_favourites_keep_discount_order(self) -> None:
        products = [self.product(brand=brand) for brand in ("A", "Folk", "B", "NN 07")]

        ranked = rank_favourites_first(products, ["nn07", "folk"])

        self.assertEqual([item.brand for item in ranked], ["Folk", "NN 07", "A", "B"])

    def test_command_line_filters_and_favourites(self) -> None:
        docs = [
            make_doc("1", url="/men/p/1", price=1.0),
            make_doc("2", url="/men/p/2", brand="Folk"),
            make_doc("3", url="/women/p/3"),
        ]
        page = {"response": {"numFound": 3, "docs": docs}}
        for suffix in (".csv", ".xlsx"):
            with self.subTest(suffix=suffix), tempfile.TemporaryDirectory() as folder:
                brands = Path(folder) / "brands.txt"
                brands.write_text("# mine\n\nfolk\n", encoding="utf-8")
                output = Path(folder) / f"out{suffix}"
                with mock.patch("tkmaxx_deals.fetch_bloomreach_page", return_value=page):
                    code = main(["--query", "q", "--section", "men", "--favourites", str(brands),
                                 "--output", str(output)])
                table = pd.read_csv(output) if suffix == ".csv" else pd.read_excel(output)

                self.assertEqual(code, 0)
                self.assertEqual(list(table["name"]), ["Item 2", "Item 1"])

    def test_missing_favourites_file(self) -> None:
        with self.assertRaises(SystemExit):
            main(["--query", "q", "--favourites", "does-not-exist.txt"])


class DealSelectionTests(unittest.TestCase):
    """Sorting, filtering and writing the export."""

    def setUp(self) -> None:
        self.products = [
            Product("Brand A", "Small discount", 90.0, 100.0, 10.0, "https://example/a", "1", "q"),
            Product("Brand A", "Big discount", 40.0, 100.0, 60.0, "https://example/b", "2", "q"),
            Product("Brand B", "No RRP", 25.0, None, None, "https://example/c", "3", "q"),
            Product("Brand C", "Deal", 50.0, 100.0, 50.0, "https://example/d", "4", "q"),
        ]

    def test_find_best_deal_per_brand(self) -> None:
        result = find_best_deals_by_brand(self.products)

        self.assertEqual([item.brand for item in result], ["Brand A", "Brand C"])
        self.assertEqual(result[0].name, "Big discount")

    def test_select_all_products_for_export(self) -> None:
        result = select_products_for_export(self.products, "all")

        self.assertEqual(len(result), 4)
        self.assertEqual(result[0].name, "Big discount")
        self.assertEqual(result[-1].name, "No RRP")

    def test_select_best_by_brand_for_export(self) -> None:
        result = select_products_for_export(self.products, "best-by-brand")

        self.assertEqual([item.brand for item in result], ["Brand A", "Brand C"])

    def test_excel_export(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "out.xlsx"
            write_products(self.products, output)
            self.assertGreater(output.stat().st_size, 0)


if __name__ == "__main__":
    unittest.main()
