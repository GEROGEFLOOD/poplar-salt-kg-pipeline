#!/usr/bin/env python3
"""Compile small Hermes fact IR into the fixed article KG schema."""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
from pathlib import Path

import jsonschema

ROOT = Path(__file__).resolve().parent
SPECIES = {
    "populus nigra": ("Populus nigra", "NCBITaxon:3691"),
    "populus euphratica": ("Populus euphratica", "NCBITaxon:75702"),
    "arabidopsis thaliana": ("Arabidopsis thaliana", "NCBITaxon:3702"),
}
ENTITY_TYPES = {"PROCESS": "BIOLOGICAL_PROCESS"}
GRADE_STRENGTH = {"L1": "LOW", "L2": "MODERATE", "L3": "HIGH", "L4": "VERY_HIGH"}
EVENT_TYPES = {
    "GENE": "GENE_TRAIT", "PROTEIN": "GENE_TRAIT", "METABOLITE": "METABOLIC_RESPONSE",
    "ION": "PHYSIOLOGICAL_RESPONSE", "TRAIT": "PHYSIOLOGICAL_RESPONSE",
    "PHENOTYPE": "PHYSIOLOGICAL_RESPONSE", "PROCESS": "STRESS_RESPONSE", "GENOTYPE": "GENE_TRAIT",
}
PERT_DIRECTION = {
    "SALT_TREATMENT": "EXPOSURE", "CHEMICAL_TREATMENT": "EXPOSURE", "OVEREXPRESSION": "GAIN_OF_FUNCTION",
    "TRANSGENE": "GAIN_OF_FUNCTION", "KNOCKOUT": "LOSS_OF_FUNCTION", "KNOCKDOWN": "LOSS_OF_FUNCTION",
    "RNAI": "LOSS_OF_FUNCTION", "CRISPR": "LOSS_OF_FUNCTION", "MUTATION": "UNKNOWN",
    "COMPLEMENTATION": "GAIN_OF_FUNCTION",
}


def norm_name(value: str) -> str:
    return re.sub(r"\s+", " ", value.strip())


def organism(raw):
    if raw is None:
        return None
    key = re.sub(r"\s+L\.?$", "", norm_name(raw), flags=re.I).lower()
    normalized, taxon = SPECIES.get(key, (norm_name(raw), None))
    return {"raw_name": raw, "normalized_name": normalized, "ncbi_taxon_id": taxon}


def term(raw, label=None, ontology=None, oid=None, exact=False):
    return {"raw_text": raw, "normalized_label": label or raw, "ontology": ontology, "ontology_id": oid,
            "mapping_status": "EXACT" if exact else "UNMAPPED", "mapping_confidence": 1.0 if exact else None}


def quant(value=None, unit=None, text=None):
    return {"value": value, "unit": unit, "value_text": text}


def entity_key(name, typ, species):
    return (norm_name(name).casefold(), typ, (species or "").casefold())


def compile_ir(ir: dict, packet: dict, task_meta: dict) -> dict:
    facts = [x for x in ir["facts"] if x["evidence_grade"] != "L0"]
    evidence_source = {x["sentence_id"]: x for x in packet["evidence_sentences"]}
    contexts, context_ids = [], {}
    for n, ctx in enumerate(ir["contexts"], 1):
        cid = f"CTX_{n:03d}"; context_ids[ctx["context_key"]] = cid
        tissues = [] if not ctx["tissue"] else [term(ctx["tissue"])]
        stressors = []
        if ctx["salt_treatment"]:
            stressors.append({"stress": term("salt stress", "salt stress"),
                              "treatment": term(ctx["salt_treatment"], "salt exposure", "PECO", "PECO:0007185", True),
                              "chemical": term("NaCl", "sodium chloride", "ChEBI", "CHEBI:26710", True)
                              if re.search(r"nacl|sodium chloride", ctx["salt_treatment"], re.I) else None,
                              "concentration": quant(), "duration": quant(),
                              "application_description": ctx["salt_treatment"]})
        contexts.append({"context_id": cid, "organism": organism(ctx["organism"]),
                         "host_organism": organism(ctx["host_organism"]), "genotype": ctx["genotype"],
                         "cultivar": None, "development_stage": None, "tissues": tissues, "stressors": stressors,
                         "environment": {"growth_system": None, "facility": None, "temperature": None,
                                         "photoperiod": None, "medium": None, "other_conditions": []},
                         "control_description": ctx["control"]})
    entities, entity_ids = [], {}
    for fact in facts:
        for side in ("subject", "object"):
            name, typ = fact[side], fact[f"{side}_type"]
            species = fact["subject_species"] if side == "subject" else None
            key = entity_key(name, typ, species)
            if key in entity_ids: continue
            eid = f"ENT_{len(entities)+1:03d}"; entity_ids[key] = eid
            entities.append({"entity_id": eid, "entity_type": ENTITY_TYPES.get(typ, typ),
                             "raw_mentions": [name], "canonical_name": norm_name(name),
                             "symbol": norm_name(name) if typ in ("GENE", "PROTEIN") else None,
                             "species_taxon_id": (organism(species) or {}).get("ncbi_taxon_id"),
                             "ontology_mapping": None, "external_ids": {}, "aliases": [],
                             "normalization_confidence": 0.8})
    perturbations, perturbation_ids = [], {}
    measurements, events = [], []
    evidence_to_events = {}
    for n, fact in enumerate(facts, 1):
        ev_id = f"EVT_{n:03d}"; ctx_id = context_ids[fact["context_key"]]
        subj = entity_ids[entity_key(fact["subject"], fact["subject_type"], fact["subject_species"])]
        obj = entity_ids[entity_key(fact["object"], fact["object_type"], None)]
        pids = []
        if fact["intervention"] != "NONE":
            pkey = (fact["intervention"], subj, ctx_id, tuple(fact["evidence_sentence_ids"]))
            if pkey not in perturbation_ids:
                pid = f"PERT_{len(perturbations)+1:03d}"; perturbation_ids[pkey] = pid
                ptype = "CRISPR_KNOCKOUT" if fact["intervention"] == "CRISPR" else fact["intervention"]
                perturbations.append({"perturbation_id": pid, "type": ptype, "target_entity_ids": [subj],
                                      "direction": PERT_DIRECTION[fact["intervention"]], "technology": None,
                                      "description": fact["intervention"], "context_ids": [ctx_id],
                                      "evidence_ids": fact["evidence_sentence_ids"]})
            pids = [perturbation_ids[pkey]]
        mids = []
        if fact["measurement"]:
            m = fact["measurement"]; mid = f"MEAS_{len(measurements)+1:03d}"; mids = [mid]
            measurements.append({"measurement_id": mid, "target_entity_id": obj,
                                 "variable": term(m["variable"]), "value": m["value"], "unit": m["unit"],
                                 "direction_vs_control": fact["direction"], "fold_change": None,
                                 "log2_fold_change": None, "p_value": m["p_value"], "adjusted_p_value": None,
                                 "sample_size": None, "assay_type": "OTHER", "context_id": ctx_id,
                                 "evidence_ids": fact["evidence_sentence_ids"]})
        events.append({"event_id": ev_id, "event_type": EVENT_TYPES[fact["subject_type"]],
                       "subject_entity_id": subj, "predicate": fact["predicate"], "object_entity_id": obj,
                       "perturbation_ids": pids, "context_ids": [ctx_id], "causal_status": fact["causal_status"],
                       "directness": "DIRECT" if fact["causal_status"] in ("INTERVENTIONAL", "MECHANISTIC") else "UNRESOLVED",
                       "outcome_direction": fact["direction"], "measurement_ids": mids,
                       "evidence_ids": fact["evidence_sentence_ids"], "negated": fact["negated"],
                       "event_confidence": {"L1": .55, "L2": .75, "L3": .9, "L4": .97}[fact["evidence_grade"]]})
        for sid in fact["evidence_sentence_ids"]:
            if sid not in evidence_source: raise ValueError(f"unknown evidence sentence {sid}")
            evidence_to_events.setdefault(sid, []).append((ev_id, fact["evidence_grade"], fact["causal_status"]))
    evidence = []
    for sid, support in evidence_to_events.items():
        row = evidence_source[sid]; grades = [x[1] for x in support]
        grade = max(grades, key=lambda x: int(x[1]))
        evidence.append({"evidence_id": sid, "source_type": "FULL_TEXT" if packet["content_level"] == "FULL_TEXT" else "ABSTRACT",
                         "section": row["section"], "subsection": None, "paragraph_id": None, "sentence_id": sid,
                         "evidence_text": row["text"], "figure_or_table": None, "method": None,
                         "evidence_category": "GENETIC_PERTURBATION" if any(x[2] == "INTERVENTIONAL" for x in support) else "PHYSIOLOGICAL",
                         "eco_term": None, "evidence_strength": GRADE_STRENGTH[grade],
                         "supports_event_ids": [x[0] for x in support], "notes": f"Project evidence grade {grade}"})
    result = {"schema_version": "1.1.0", "vocabulary_version": "1.1.0", "extraction_protocol_version": "1.1.0",
              "article": {"paper_id": task_meta["task_id"], "doi": task_meta["doi"], "pmid": None, "pmcid": None,
                          "title": ir["article"]["title"], "journal": None, "year": ir["article"]["year"],
                          "article_type": ir["article"]["article_type"], "language": "en",
                          "fulltext_source": task_meta["source_file"],
                          "species_focus": [x for x in {json.dumps(c["organism"], sort_keys=True): c["organism"] for c in contexts if c["organism"]}.values()]},
              "study_contexts": contexts, "entities": entities, "perturbations": perturbations,
              "measurements": measurements, "biological_events": events, "evidence": evidence,
              "quality_control": {"is_primary_research": ir["article"]["article_type"] == "RESEARCH_ARTICLE",
                                  "has_full_text": packet["content_level"] == "FULL_TEXT", "extraction_status": "COMPLETE",
                                  "validation_passed": True, "unmapped_terms": [], "ambiguous_entities": [],
                                  "missing_critical_fields": [], "warnings": ir["warnings"], "model_name": None,
                                  "model_version": None, "extraction_timestamp": dt.datetime.now(dt.timezone.utc).isoformat()}}
    schema = json.loads((ROOT / "config" / "poplar_salt_article_event.schema.v1.1.json").read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator(schema).validate(result)
    return result


def main():
    p = argparse.ArgumentParser(); p.add_argument("ir"); p.add_argument("packet"); p.add_argument("task_meta"); p.add_argument("output")
    a = p.parse_args()
    result = compile_ir(json.load(open(a.ir)), json.load(open(a.packet)), json.load(open(a.task_meta)))
    Path(a.output).write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")


if __name__ == "__main__": main()
