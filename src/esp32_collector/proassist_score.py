"""Score recorded ProAssist streams on the Arrow grid or the source timeline."""

from collections import Counter, defaultdict
from collections.abc import Iterable
from importlib.util import find_spec
import math
from pathlib import Path
from statistics import mean
import subprocess
import sys
from tempfile import TemporaryDirectory

from .evaluation_data import PROASSIST_FPS, PROASSIST_SPLITS
from .evaluation_score import source_time
from .proassist_source import SOURCE_TIMELINE


DEFAULT_STS_MODEL = "sentence-transformers/all-mpnet-base-v2"
SEMANTIC_THRESHOLD = 0.5
NLG_METRICS = ("Bleu_1", "Bleu_2", "Bleu_3", "Bleu_4", "CIDEr", "METEOR")


def _frame_index(time_s: float, case_id: str) -> int:
    position = time_s * PROASSIST_FPS
    index = round(position)
    if not math.isclose(position, index, abs_tol=1e-6, rel_tol=0.0):
        raise ValueError(f"{case_id} does not use the official 2 fps frame timeline. Rerun a named ProAssist split")
    return index


def _generated_replies(record):
    for event in record["events"]:
        if event["type"] != "message":
            continue
        text = event["payload"]["text"].strip()
        if not text:
            continue
        time_s = source_time(event, record["frame_times_ns"])
        if time_s is None:
            raise ValueError(f'ProAssist prediction in {record["id"]} is missing the source frame')
        yield time_s, text


def _frame_outputs(record: dict, frame_output) -> list:
    case_id = record["id"]
    start = _frame_index(record["start_s"], case_id)
    stop = _frame_index(record["stop_s"], case_id)
    frames = [
        frame_output(
            gen="", ref="", frame_idx_in_stream=index - start, frame_idx_in_original_video=index,
            timestamp_in_stream=(index - start + 1) / PROASSIST_FPS,
        )
        for index in range(start, stop + 1)
    ]
    for target in record["targets"]:
        index = _frame_index(target["reference_time_s"], case_id) - start
        if not 0 <= index < len(frames) or frames[index].ref:
            raise ValueError(f"Invalid reference frame in ProAssist case {case_id}")
        frames[index].ref = target["expected"]

    for time_s, text in _generated_replies(record):
        index = _frame_index(time_s, case_id) - start
        if not 0 <= index < len(frames) or frames[index].gen:
            raise ValueError(f"Invalid prediction frame in ProAssist case {case_id}")
        frames[index].gen = text
    return frames


def _source_outputs(record, frame_output):
    start = record["start_s"]
    references = [frame_output(gen="", ref=target["expected"], timestamp_in_stream=target["reference_time_s"] - start)
                  for target in record["targets"]]
    generated = [frame_output(gen=text, ref="", timestamp_in_stream=time_s - start)
                 for time_s, text in _generated_replies(record)]
    return references, generated


def _match_source_times(references, generated, window, semantic_cost, match_result):
    from scipy.sparse import csr_matrix
    from scipy.sparse.csgraph import min_weight_full_bipartite_matching

    lo, hi = window
    span = max(abs(lo), abs(hi))
    pairs = []
    for g, prediction in enumerate(generated):
        for r, reference in enumerate(references):
            delta = reference.timestamp_in_stream - prediction.timestamp_in_stream
            if lo <= delta <= hi:
                pairs.append((g, r, 0.3 * (abs(delta) / span) ** 1.5))
    ref_count, gen_count = len(references), len(generated)
    links = {}
    if pairs:
        texts = [(generated[g].gen, references[r].ref) for g, r, _ in pairs]
        for (g, r, penalty), cost in zip(pairs, semantic_cost(texts), strict=True):
            value = float(cost)
            links[g, r] = (value + penalty, 1.0 - value)

    # Each prediction has a private silence column at cost 1. Shift every
    # edge by 1 so the sparse assignment also includes perfect matches.
    rows = [*range(gen_count), *(g for g, _ in links)]
    columns = [*range(ref_count, ref_count + gen_count), *(r for _, r in links)]
    weights = [2.0] * gen_count + [1.0 + cost for cost, _ in links.values()]
    matrix = csr_matrix((weights, (rows, columns)), shape=(gen_count, ref_count + gen_count))
    matched, redundant, match_costs, semantic_scores = [], [], [], []
    matched_refs = set()
    rows, columns = min_weight_full_bipartite_matching(matrix)
    for g, r in zip(rows, columns, strict=True):
        if r >= ref_count:
            redundant.append(generated[g])
        else:
            matched.append((generated[g], references[r]))
            matched_refs.add(r)
            cost, similarity = links[g, r]
            match_costs.append(cost)
            semantic_scores.append(similarity)
    missed = [ref for r, ref in enumerate(references) if r not in matched_refs]
    return match_result(matched, missed, redundant, match_costs, semantic_scores)


class _PtbTokenizer:
    """Run the upstream PTB settings without writing into the upstream checkout."""

    def __init__(self, tokenizer):
        upstream_jar = Path(sys.modules[tokenizer.__module__].__file__).with_name(tokenizer.corenlp_jar)
        self.jar = upstream_jar
        if not self.jar.is_file():
            module = find_spec("pycocoevalcap.tokenizer.ptbtokenizer")
            if module is not None and module.origin is not None:
                self.jar = Path(module.origin).with_name(tokenizer.corenlp_jar)
        if not self.jar.is_file():
            raise ValueError(f"Install the Stanford PTB tokenizer JAR ({tokenizer.corenlp_jar})")
        self.punctuation = frozenset(tokenizer.punctuations)

    def tokenize(self, corpus):
        ids = [key for key, texts in corpus.items() for _ in texts]
        sentences = [text.replace("\n", " ") for texts in corpus.values() for text in texts]
        command = [
            "java", "-cp", str(self.jar), "edu.stanford.nlp.process.PTBTokenizer",
            "-preserveLines", "-lowerCase", "-maxLength", "2048",
        ]
        with TemporaryDirectory() as temporary:
            input_path = Path(temporary) / "captions.txt"
            input_path.write_text("\n".join(sentences) + "\n", encoding="utf-8")
            try:
                result = subprocess.run([*command, str(input_path)], capture_output=True, check=True, text=True)
            except (OSError, subprocess.CalledProcessError) as error:
                raise ValueError("ProAssist NLG scoring requires Java and the Stanford PTB tokenizer") from error
        lines = result.stdout.splitlines()
        if len(lines) != len(ids):
            raise ValueError("ProAssist PTB tokenizer returned the wrong number of lines")
        outputs = defaultdict(list)
        for key, line in zip(ids, lines, strict=True):
            outputs[key].append(" ".join(token for token in line.split() if token not in self.punctuation))
        return outputs


def _ratio(numerator, denominator) -> float:
    return numerator / denominator if denominator else 0.0


def _metrics(matches, nlg) -> dict:
    paired = []
    missed = redundant = 0
    for match in matches:
        paired.extend(
            (g, r, s) for (g, r), s in zip(match.matched, match.semantic_scores, strict=True)
        )
        missed += len(match.missed)
        redundant += len(match.redundant)
    good = [(g, r, s) for g, r, s in paired if s > SEMANTIC_THRESHOLD]
    comparable_semantics = [s for _, _, s in paired if s >= SEMANTIC_THRESHOLD]
    total_pairs = len(paired)
    matched = len(good)
    jaccard = _ratio(matched, total_pairs + redundant + missed)
    precision = _ratio(matched, total_pairs + redundant)
    recall = _ratio(matched, total_pairs + missed)
    timings = [abs(g.timestamp_in_stream - r.timestamp_in_stream) for g, r, _ in good]
    metrics = {
        "num_matched": matched,
        "num_mismatched": total_pairs - matched,
        "num_missed": missed,
        "num_redundant": redundant,
        "jaccard_index": jaccard,
        "missing_rate": _ratio(missed, total_pairs + missed),
        "redundant_rate": _ratio(redundant, total_pairs + redundant),
        "precision": precision,
        "recall": recall,
        "F1": _ratio(2 * precision * recall, precision + recall),
        "semantic_score": mean(comparable_semantics) if comparable_semantics else 0.0,
        "time_diff": mean(timings) if timings else 0.0,
    }
    if good:
        refs = {str(i): [r.ref] for i, (_, r, _) in enumerate(good)}
        hyps = {str(i): g.gen for i, (g, _, _) in enumerate(good)}
        nlg_scores = nlg(refs, hyps)
    else:
        nlg_scores = dict.fromkeys(NLG_METRICS, 0.0)
    for metric, score in nlg_scores.items():
        metrics[metric] = float(score)
        metrics[f"{metric}_w"] = jaccard * float(score)
    return metrics


def score_proassist(
    records: Iterable[dict], *, repo: Path, sts_model: str = DEFAULT_STS_MODEL,
) -> dict:
    """Return metrics by dataset subset, split and pipeline, plus pooled scores."""
    records = [record for record in records if record["dataset"] == "proassist"]
    timelines = {record.get("media_timeline") for record in records}
    if len(timelines) > 1:
        raise ValueError("Score ProAssist Arrow and original-video runs separately")
    use_source_times = SOURCE_TIMELINE in timelines
    repo = Path(repo).expanduser().resolve()
    if not (repo / "mmassist" / "eval" / "evaluators" / "pred_match.py").is_file():
        raise ValueError("--proassist-repo must point to the official ProAssist checkout")
    sys.path.insert(0, str(repo))
    try:
        from mmassist.eval.eval_utils import get_match_time_window
        from mmassist.eval.evaluators.pred_match import MatchResult, find_match, get_semantic_match_cost
        from mmassist.eval.runners.stream_inference import FrameOutput
        from sentence_transformers import SentenceTransformer
    except ImportError as error:
        raise ValueError(f"Install ProAssist's offline scoring dependencies ({error})") from error

    sts = None
    scorer = None

    def nlg(refs, hyps):
        nonlocal scorer
        if scorer is None:
            try:
                from mmassist.eval.metrics.nlg_scorer import NLGEval, PTBTokenizer
            except ImportError as error:
                raise ValueError("ProAssist NLG scoring requires pycocoevalcap") from error
            tokenizer = _PtbTokenizer(PTBTokenizer)
            scorer = NLGEval()
            scorer.tokenizer = tokenizer
        return scorer.compute_metrics(refs, hyps)

    matched_groups = defaultdict(list)
    pool = defaultdict(list)
    failures = Counter()
    for record in records:
        subset, split = record.get("subset"), record.get("split")
        if not subset or split not in PROASSIST_SPLITS:
            raise ValueError("Official ProAssist scoring needs subset and split metadata. Rerun a named split")
        key = (subset, split, record["pipeline"])
        if any(event["type"] == "status" and event["payload"].get("mode") == "vision-check"
               for event in record["events"]):
            raise ValueError("ProAssist response scoring requires the full model. Rerun outside vision-check mode")
        if record["status"] != "completed":
            failures[key] += 1
            continue
        if use_source_times:
            references, generated = _source_outputs(record, FrameOutput)
        else:
            frames = _frame_outputs(record, FrameOutput)
            references = [frame for frame in frames if frame.ref]
            generated = [frame for frame in frames if frame.gen]
        if not generated or not references:
            match = MatchResult([], references, generated, [], [])
        else:
            if sts is None:
                try:
                    sts = SentenceTransformer(sts_model, device="cpu", local_files_only=True)
                except (OSError, TypeError) as error:
                    raise ValueError(f"Cannot load the local ProAssist semantic scorer {sts_model!r}") from error
            window = get_match_time_window(subset)
            if use_source_times:
                match = _match_source_times(
                    references, generated, window,
                    lambda texts: get_semantic_match_cost(texts, sts, batch_size=128), MatchResult,
                )
            else:
                match = find_match(
                    frames, sts_model=sts, match_window=tuple(int(s * PROASSIST_FPS) for s in window),
                    dist_func_factor=0.3, dist_func_power=1.5, batch_size=128,
                )
        matched_groups[key].append(match)
        pool[key[1:]].append(match)

    return {
        **({"timeline": SOURCE_TIMELINE, "matching": "timestamped_utterances"} if use_source_times
           else {"fps": PROASSIST_FPS}),
        "sts_model": sts_model,
        "semantic_threshold": SEMANTIC_THRESHOLD,
        "per_subset": [
            {"subset": subset, "split": split, "pipeline": pipeline, "cases": len(matches),
             "failed_cases": failures[(subset, split, pipeline)], **_metrics(matches, nlg)}
            for (subset, split, pipeline), matches in sorted(matched_groups.items())
        ],
        "pooled": [
            {"split": split, "pipeline": pipeline, "cases": len(matches), **_metrics(matches, nlg)}
            for (split, pipeline), matches in sorted(pool.items())
        ],
        "failed_cases": sum(failures.values()),
    }
