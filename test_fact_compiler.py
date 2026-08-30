import unittest

from compile_fact_ir import compile_ir


class CompilerTest(unittest.TestCase):
    def test_negative_salt_result_compiles_to_standard_schema(self):
        ir = {
            "task_id": "PSKG-TEST-A001",
            "article": {"title": "Test article", "year": 2020, "article_type": "RESEARCH_ARTICLE"},
            "contexts": [{"context_key": "C1", "organism": "Populus nigra", "host_organism": None,
                          "genotype": "line 17", "tissue": "leaf", "salt_treatment": "3‰ NaCl for 20 d",
                          "control": "wild type", "evidence_sentence_ids": ["S0001"]}],
            "facts": [{"subject": "line 17", "subject_type": "GENOTYPE", "subject_species": "Populus nigra",
                       "predicate": "AFFECTS", "object": "salt tolerance", "object_type": "TRAIT",
                       "context_key": "C1", "intervention": "TRANSGENE", "direction": "UNCHANGED",
                       "causal_status": "INTERVENTIONAL", "evidence_sentence_ids": ["S0001"],
                       "evidence_grade": "L2", "negated": False, "measurement": None}],
            "warnings": ["No clear improvement in salt tolerance."],
        }
        packet = {"content_level": "FULL_TEXT", "evidence_sentences": [
            {"sentence_id": "S0001", "section": "RESULTS", "text": "There was no clear improvement in salt tolerance."}
        ]}
        meta = {"task_id": "PSKG-TEST-A001", "doi": "10.test/example", "source_file": "test.txt"}
        out = compile_ir(ir, packet, meta)
        self.assertEqual(out["biological_events"][0]["outcome_direction"], "UNCHANGED")
        self.assertEqual(out["biological_events"][0]["predicate"], "AFFECTS")
        self.assertTrue(out["quality_control"]["validation_passed"])


if __name__ == "__main__":
    unittest.main()
