from __future__ import annotations
from contextlib import closing

import tempfile
import unittest
from pathlib import Path

from js_retrieval.api_input import normalize_api_request
from js_retrieval.api_search import _endpoint_matches, get_api, search_apis
from js_retrieval.database import connect
from js_retrieval.indexer import index_root


class ApiSearchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "scripts"
        self.root.mkdir()
        self.db = Path(self.temp.name) / "index.sqlite3"
        (self.root / "orders.js").write_text(
            "const apiBase='https://api.example.test/v1'; const client=axios.create({baseURL:apiBase}); "
            "const getOrders=()=>client.get('/orders',{params:{page:1,status:'open'}}); "
            "const saveOrder=()=>client.post('/orders',{skuId:1,quantity:2}); "
            "const submitOrder=()=>fetch('/checkout',{method:'POST',body:JSON.stringify({skuId:1,quantity:2})});",
            encoding="utf-8",
        )
        self.report = index_root(self.root, self.db, with_embeddings=False)

    def tearDown(self):
        self.temp.cleanup()

    def test_extracts_get_post_base_url_params_and_body(self):
        self.assertEqual(self.report["parse_errors"], 0)
        self.assertEqual(self.report["api_candidates_in_root"], 3)
        with closing(connect(self.db)) as conn:
            rows = conn.execute("SELECT * FROM api_candidates").fetchall()
            self.assertEqual(len(rows), 3)
            get_row = next(row for row in rows if row["method"] == "GET")
            self.assertEqual(get_row["api_path"], "/v1/orders")
            self.assertEqual(get_row["host"], "api.example.test")
            self.assertEqual(get_row["params_json"], '["page", "status"]')
            posts = [row for row in rows if row["method"] == "POST"]
            self.assertTrue(all(row["body_fields_json"] == '["quantity", "skuId"]' for row in posts))

    def test_normalizes_aliases_and_rejects_bad_fields(self):
        result = normalize_api_request({"description": "查询订单", "endpoint": "/v1/orders", "parameters": "page,status"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["normalized"]["method"], "GET")
        self.assertFalse(result["normalized"]["method_explicit"])
        self.assertFalse(normalize_api_request({"intent": "查询", "unexpected": True})["ok"])
        self.assertFalse(normalize_api_request('{"intent": invalid}')["ok"])
        self.assertFalse(normalize_api_request({1: "not a valid JSON object key"})["ok"])
        self.assertFalse(normalize_api_request({"url": "https://["})["ok"])
        self.assertFalse(normalize_api_request('[{"intent":"查询"}]')["ok"])

    def test_normalizes_freeform_http_request_and_labeled_fields(self):
        result = normalize_api_request(
            '提交订单 POST https://API.example.test/v1/orders params: page,status; '
            'body fields: skuId,quantity; response: orderId; module 835; function: "saveOrder"'
        )
        self.assertTrue(result["ok"], result)
        normalized = result["normalized"]
        self.assertEqual(normalized["method"], "POST")
        self.assertTrue(normalized["method_explicit"])
        self.assertEqual(normalized["path"], "/v1/orders")
        self.assertEqual(normalized["host"], "api.example.test")
        self.assertEqual(normalized["params"], ["page", "status"])
        self.assertEqual(normalized["body_fields"], ["skuId", "quantity"])
        self.assertEqual(normalized["response_fields"], ["orderId"])
        self.assertEqual(normalized["module_id"], "835")
        self.assertEqual(normalized["symbols"], ["saveOrder"])

        simple = normalize_api_request("POST /orders")
        self.assertTrue(simple["ok"], simple)
        self.assertEqual(simple["normalized"]["path"], "/orders")
        self.assertEqual(simple["normalized"]["method"], "POST")
        quoted_method = normalize_api_request('Use "GET" for /orders')
        self.assertTrue(quoted_method["ok"])
        self.assertEqual(quoted_method["normalized"]["symbols"], [])

    def test_ambiguous_freeform_methods_are_not_guessed(self):
        result = normalize_api_request("GET or POST /orders")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["normalized"]["method"], "")
        self.assertFalse(result["normalized"]["method_explicit"])
        explicit = normalize_api_request({"intent": "GET /orders"})
        self.assertTrue(explicit["ok"])
        self.assertEqual(explicit["normalized"]["method"], "GET")
        self.assertTrue(explicit["normalized"]["method_explicit"])

    def test_exact_url_and_chinese_intent_return_original_call_evidence(self):
        with closing(connect(self.db)) as conn:
            normalized = normalize_api_request({"http_method": "GET", "url": "https://api.example.test/v1/orders", "params": ["page", "status"]})
            result = search_apis(conn, normalized["normalized"])
            self.assertEqual(result["results"][0]["method"], "GET")
            self.assertEqual(result["results"][0]["path"], "/v1/orders")
            detail = get_api(conn, result["results"][0]["api_id"])
            self.assertTrue(detail["found"])
            wrong_method = normalize_api_request({"method": "DELETE", "path": "/v1/orders"})
            mismatch = search_apis(conn, wrong_method["normalized"])
            self.assertEqual(mismatch["count"], 0)
            wrong_path = normalize_api_request({"method": "GET", "path": "/v1/orders/archive"})
            self.assertEqual(search_apis(conn, wrong_path["normalized"])["count"], 0)
            wrong_host = normalize_api_request({"method": "GET", "url": "https://wrong.example.test/v1/orders"})
            self.assertEqual(search_apis(conn, wrong_host["normalized"])["count"], 0)
            wrong_fields = normalize_api_request({"path": "/v1/orders", "params": ["missing"]})
            self.assertEqual(search_apis(conn, wrong_fields["normalized"])["count"], 0)

    def test_dynamic_endpoint_matching_is_segment_bounded(self):
        self.assertTrue(_endpoint_matches("/users/42/orders", "/users/${userId}/orders"))
        self.assertTrue(_endpoint_matches("/users/42", "/users/:userId"))
        self.assertFalse(_endpoint_matches("/users/42/orders/extra", "/users/:userId/orders"))

    def test_resolves_concrete_path_against_template_endpoint(self):
        (self.root / "users.js").write_text(
            "const getUser=(id)=>axios.get(`/users/${id}`);", encoding="utf-8"
        )
        report = index_root(self.root, self.db, with_embeddings=False)
        self.assertEqual(report["parse_errors"], 0)
        with closing(connect(self.db)) as conn:
            request = normalize_api_request("GET /users/42")
            result = search_apis(conn, request["normalized"])
            self.assertEqual(result["count"], 1, result)
            self.assertEqual(result["results"][0]["path"], "/users/${}")
            self.assertEqual(result["results"][0]["matched_by"], ["method", "path_template"])
