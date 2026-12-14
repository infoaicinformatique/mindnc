"""Réponse aux questions : recherche filtrée par droits (fiches validées en premier), réponse
strictement fondée sur les extraits, statut des valeurs (confirmée, contradiction connue),
calculs exécutés par l'outil, et escalade vers Claude sur extraits filtrés si la question
est complexe."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field, replace
from typing import Callable

from .calc import apply_calc_blocks

from .claude import ESCALATE_TOKEN, ClaudeClient, filter_hits, redact, should_escalate
from .facts import FactStore
from .models import ModelError, OpenAICompat
from .motscles import fuse, lexicon, query_terms
from .store import Hit, Store

log = logging.getLogger("pbkb.answer")

SYSTEM = """Tu es Atlas, l'assistant technique du Palm Beach (Cannes).
Règles impératives :
1. Réponds UNIQUEMENT à partir des extraits fournis. N'invente rien, ne complète pas avec tes connaissances.
2. Après chaque information, cite sa source entre crochets, ex. [2]. Une phrase sans source est interdite.
3. Si les extraits ne permettent pas de répondre, dis-le clairement : « Je ne trouve pas cette information dans les documents auxquels vous avez accès. »
4. Une fiche VALIDÉE est la version officielle : elle prime sur les autres documents. Si un document la contredit, donne la valeur de la fiche et signale l'écart.
5. Si deux extraits se contredisent (adresse IP, emplacement, référence, cote…), ne choisis pas : écris « ⚠️ Contradiction » et donne chaque version avec sa source. Reprends aussi les contradictions connues listées dans « Statut des valeurs ».
6. Quand « Statut des valeurs » indique qu'une valeur est confirmée, exacte ou officielle, précise-le (ex. « valeur confirmée »). Si elle est « à confirmer » ou en désaccord entre lectures, dis-le.
7. Ne fais JAMAIS de calcul toi-même, n'écris jamais de résultat de calcul. Écris à la place un bloc :
```calc
nom_valeur = 12.40   # [1]
autre_valeur = 8.20  # [2]
resultat = nom_valeur * autre_valeur
```
(une valeur relevée par ligne avec sa source en commentaire, puis les calculs ; points décimaux ; noms sans espaces). L'outil l'exécutera et affichera le résultat.
8. Les cotes issues d'un plan AutoCAD sont exactes ; les descriptions visuelles et les transcriptions peuvent contenir des erreurs : signale-le si ta réponse en dépend.
9. Réponds en français, de façon brève et précise. N'écris jamais de caractères chinois, japonais ou coréens : recopie les noms propres (entreprises, références) exactement comme dans les extraits."""

LOCAL_ESCALATION = (f"\n10. Si la question demande une analyse, une comparaison ou un raisonnement que tu ne peux pas "
                    f"mener de façon fiable à partir de ces extraits, réponds uniquement : {ESCALATE_TOKEN}")


PISTES = """

MODE « PISTES » : la personne cherche aussi des éléments proches pour nourrir sa réflexion. Commence
TOUJOURS par une seule ligne « En bref : <une phrase de 25 mots au plus : trouvé ou non, et le nombre de
pistes> », puis ta réponse en deux parties, avec ces titres exacts :

**Réponse exacte**
Ce que les extraits disent précisément sur la question, avec sources (règles 1 à 9). Si rien ne répond
exactement : « Je ne trouve pas cette information dans les documents auxquels vous avez accès. »

**Pistes approchantes (à vérifier)**
Au plus {max} éléments PROCHES de la question (équipement, local, lot, document, fournisseur, procédure
comparables), les plus utiles d'abord, un par ligne : « – <élément> : <ce qui le rapproche de la question> ;
<ce qui l'en distingue> [n] ». Chaque piste cite sa source. Ne déduis JAMAIS une valeur (référence, adresse
IP, puissance, cote, prix, date) d'un cas voisin : une piste montre où chercher ou à quoi comparer, elle ne
donne pas la réponse. Ne répète pas la réponse exacte. Sans élément vraiment proche : « Aucune piste proche
dans les documents. »"""


@dataclass
class Answer:
    text: str
    sources: list[Hit]
    engine: str = "local"  # "local" | "claude"
    notes: list[str] = field(default_factory=list)


@dataclass
class ClaudeOptions:
    client: ClaudeClient
    excluded_paths: list[str] = field(default_factory=list)
    excluded_groups: list[str] = field(default_factory=list)


NOTE = {"ocr": " (OCR)", "vision": " (lu par le modèle de vision)", "transcript": " (transcription)",
        "fiche": " (FICHE VALIDÉE)", "brouillon": " (fiche brouillon, non validée)"}
CHECK = {"ocr": " (OCR — à vérifier)", "vision": " (lecture visuelle — à vérifier)",
         "transcript": " (transcription — à vérifier)", "fiche": " (fiche validée)",
         "brouillon": " (fiche brouillon)", "dwg-texte": " (textes du plan, lecture simplifiée)"}


def format_context(hits: list[Hit]) -> str:
    return "\n\n".join(
        f"[{i}] {h.name}, {h.label}{NOTE.get(h.method, '')}\n{h.text}"
        for i, h in enumerate(hits, start=1)
    )


def query_vector(embedder, text: str) -> list[float]:
    """Vecteur d'une question (avec la consigne propre au modèle d'embeddings, s'il en a une)."""
    if hasattr(embedder, "embed_query"):
        return embedder.embed_query(text)
    return embedder.embed([text])[0]


def retrieve(question: str, groups: list[str], store: Store, embedder: OpenAICompat, k: int,
             keywords: bool = True, synonyms_file: str = "config/synonymes.yaml") -> list[Hit]:
    """Fiches validées d'abord, puis les extraits : recherche par le sens fusionnée (par rang) avec la
    recherche par mots exacts et synonymes (sigles, mots courts, nom de fichier et dossier)."""
    vec = query_vector(embedder, question)
    fiches = [h for h in store.search(vec, groups, 3, kind="fiche") if h.score >= 0.3]
    seen = {(h.file_id, h.page, h.text) for h in fiches}
    dense = store.search(vec, groups, 2 * k if keywords else k)
    exact: list[Hit] = []
    if keywords:
        try:
            exact = store.keyword_search(query_terms(question, lexicon(synonyms_file)), groups, 2 * k)
        except Exception:  # la recherche par le sens suffit à répondre
            log.warning("recherche par mots exacts en échec", exc_info=True)
    merged = fuse(dense, exact, k=3 * k) if exact else dense
    rest = [h for h in merged if (h.file_id, h.page, h.text) not in seen]
    return (fiches + rest[:k])[: k + len(fiches)]


def status_block(hits: list[Hit], facts: FactStore | None, max_lines: int = 25,
                 groups: list[str] | None = None) -> str:
    """Statut des valeurs des documents retrouvés : confirmées, en désaccord, contradictions connues.

    Les contradictions sont limitées aux sources visibles par ces groupes (celles de l'utilisateur).
    """
    if facts is None or not hits:
        return ""
    numbers = {}
    for i, h in enumerate(hits, start=1):
        numbers.setdefault((h.file_id, h.label), i)
    rows = [r for r in facts.for_files({h.file_id for h in hits}) if (r["file_id"], r["loc"]) in numbers]
    lines = []
    for r in rows[:max_lines]:
        n = numbers[(r["file_id"], r["loc"])]
        extra = ""
        if r["status"] == "désaccord":
            extra = " ; autres lectures : " + ", ".join(json.loads(r["alternatives"] or "[]"))
        lines.append(f"- {r['entity']} — {r['attribute']} = {r['value']} [{n}] : {r['status']}"
                     f" (lectures : {r['readers']}){extra}")
    keys = {(r["ekey"], r["akey"]) for r in rows}
    for c in facts.contradictions_for(keys, groups):
        detail = json.loads(c["detail"])
        versions = " / ".join(f"{d['valeur']}{' (fiche)' if d['officielle'] else ''} ({'; '.join(d['sources'])})"
                              for d in detail)
        lines.append(f"- ⚠️ {c['kind'].capitalize()} connue : {c['entity']} — {c['attribute']} : {versions}")
    return "Statut des valeurs :\n" + "\n".join(lines) if lines else ""


SECRETS_NOTE = ("Les mots de passe, codes d'accès et clés ne sont jamais affichés dans le chat : "
                "ouvrez le document source (lien ci-dessous) pour les consulter.")


def mask_secrets(hits: list[Hit]) -> tuple[list[Hit], int]:
    """Masque mots de passe, codes et clés dans les extraits AVANT qu'ils n'atteignent un modèle."""
    out, n = [], 0
    for h in hits:
        text, k = redact(h.text)
        n += k
        out.append(replace(h, text=text) if k else h)
    return out, n


# Idéogrammes et syllabaires CJK : les modèles Qwen en glissent parfois un au milieu d'un mot français
# (ex. « 蒙élec » pour « Montelec »). Les documents du Palm Beach n'en contiennent pas.
_CJK = re.compile(r"[\u3000-\u303f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff\uff00-\uffef]+")


def strip_cjk(text: str) -> str:
    """Retire les caractères chinois, japonais ou coréens parasites d'une réponse en français."""
    if not _CJK.search(text):
        return text
    log.warning("caractères CJK retirés de la réponse : %s", "".join(_CJK.findall(text))[:40])
    return _CJK.sub("", text)


REFORMULATE = """Tu prépares des recherches dans une base documentaire d'entreprise (plans, DOE, notices, \
contrats, factures, procédures…). Pour la question ci-dessous, écris {n} requêtes de recherche différentes, \
en français, une par ligne, sans numéro ni commentaire. Varie le vocabulaire : synonymes et termes de métier \
(ex. « rack » → « baie de brassage », « VDI »), sigles et leur forme développée, et les sous-sujets utiles \
pour répondre (localisation, équipements, alimentation, références, documents types).

Question : {question}"""

REFORMULATE_PISTES = """ Élargis aussi : sujets voisins, équipements ou locaux comparables, autres lots ou bâtiments, documents qui traitent d'un cas semblable."""


def reformulate(question: str, llm, n: int, wider: bool = False) -> list[str]:
    """Reformulations de la question pour des recherches complémentaires ([] en cas d'échec)."""
    if n <= 0:
        return []
    try:
        prompt = REFORMULATE.format(n=n, question=question)
        if wider:
            prompt = prompt.replace("\n\nQuestion :", REFORMULATE_PISTES + "\n\nQuestion :", 1)
        text = llm.chat([{"role": "user", "content": prompt}],
                        temperature=0.3, max_tokens=400)
    except Exception:
        log.warning("reformulation de la question impossible : recherche simple", exc_info=True)
        return []
    text = strip_cjk(re.sub(r"<think>.*?</think>", "", text or "", flags=re.S))
    out: list[str] = []
    for line in text.splitlines():
        q = re.sub(r"^\s*(?:[-*•]|\d+[.)])\s*", "", line).strip().strip('"«» ')
        if 3 <= len(q) <= 200 and q.lower() != question.lower().strip() and q not in out:
            out.append(q)
    return out[:n]


def retrieve_multi(question: str, groups: list[str], store: Store, embedder: OpenAICompat, k: int,
                   keywords: bool = True, synonyms_file: str = "config/synonymes.yaml", llm=None,
                   reformulations: int = 0, multi_k: int = 0, wider: bool = False,
                   per_file: int = 0) -> list[Hit]:
    """Plusieurs recherches (la question, puis ses reformulations) fusionnées par rang : un sujet
    dispersé dans plusieurs documents (baie, alimentation, câblage…) est mieux couvert qu'avec une seule.
    Les fiches validées restent en tête."""
    base = retrieve(question, groups, store, embedder, k, keywords, synonyms_file)
    queries = reformulate(question, llm, reformulations, wider) if llm is not None else []
    if not queries:
        return base
    log.info("recherches complémentaires : %s", " | ".join(queries))
    lists = [base] + [retrieve(q, groups, store, embedder, k, keywords, synonyms_file) for q in queries]
    fiches = [h for h in base if h.kind == "fiche"]
    seen = {(h.file_id, h.page, h.text) for h in fiches}
    total = max(k, multi_k or k)
    rest = [h for h in fuse(*lists, k=(total + len(fiches)) * (3 if per_file else 1))
            if (h.file_id, h.page, h.text) not in seen]
    if per_file:  # diversité : un même document ne prend pas toute la place (pistes)
        count: dict = {}
        kept = []
        for h in rest:
            count[h.file_id] = count.get(h.file_id, 0) + 1
            if count[h.file_id] <= per_file:
                kept.append(h)
        rest = kept
    return fiches + rest[:total]


def _finish(text: str, hits: list[Hit], engine: str, notes: list[str], masked: bool = False) -> Answer:
    text = strip_cjk(re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip())
    text, n_out = redact(text)  # filet de sécurité : rien ne sort en clair, même recopié par le modèle
    if (masked or n_out) and SECRETS_NOTE not in notes:
        notes = notes + [SECRETS_NOTE]
    text = apply_calc_blocks(text)
    cited = sorted({int(n) for n in re.findall(r"\[(\d+)\]", text) if 1 <= int(n) <= len(hits)})
    lines = [text, ""]
    lines += [f"_{n}_" for n in notes]
    lines.append("**Sources**")
    if cited:
        for n in cited:
            h = hits[n - 1]
            lines.append(f"[{n}] {h.name}, {h.label}{CHECK.get(h.method, '')} — {h.link}")
    else:
        lines.append("_Aucune source citée : réponse à considérer comme non vérifiée._")
    return Answer("\n".join(lines), [hits[n - 1] for n in cited], engine, notes)


def _names(names: list[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " et " + names[-1]


def answer(question: str, groups: list[str], store: Store, embedder: OpenAICompat, llm: OpenAICompat,
           k: int = 8, **kw) -> Answer:
    """Réponse à partir des documents autorisés. Dans un salon (groups = Audience), seuls les documents
    lisibles par tous ses membres servent ; si d'autres documents répondent à la question, la réponse
    dit quels membres n'y ont pas accès (sans rien en révéler d'autre)."""
    members = getattr(groups, "members", None)
    if not members:
        return _answer(question, groups, store, embedder, llm, k, **kw)
    a = _answer(question, groups, store, embedder, llm, k, **kw)
    from .acl import can_see

    try:
        mine = retrieve(question, list(groups), store, embedder, k, kw.get("keywords", True),
                        kw.get("synonyms_file", "config/synonymes.yaml"))  # ce que le demandeur seul pourrait lire
    except Exception:
        log.exception("contrôle des documents réservés impossible")
        return a
    blocked = [h for h in mine if not can_see(h.groups, groups)]
    who = sorted({name for h in blocked for name in groups.blocking(h.groups)})
    if not who:
        return a
    plural = len(who) > 1
    if not a.sources:
        text = (f"Je ne peux pas répondre dans ce salon : les documents qui en parlent ne sont pas accessibles à "
                f"{_names(who)}, {'membres' if plural else 'membre'} de ce salon. "
                "Posez-moi la question en message privé.")
        return Answer(text, [], a.engine, a.notes + [text])
    note = (f"D'autres documents sur ce sujet n'ont pas été utilisés : {_names(who)} "
            f"{'n’y ont' if plural else 'n’y a'} pas accès. Pour une réponse complète, posez-moi la question "
            "en message privé.")
    return Answer(a.text + f"\n\n_{note}_", a.sources, a.engine, a.notes + [note])


def _answer(question: str, groups: list[str], store: Store, embedder: OpenAICompat, llm: OpenAICompat,
           k: int = 8, facts: FactStore | None = None, claude: ClaudeOptions | None = None,
           uid: str | None = None, notify: Callable[[str], None] | None = None,
           user_context: str = "", mask: bool = True, keywords: bool = True,
           synonyms_file: str = "config/synonymes.yaml", reformulations: int = 0, multi_k: int = 0,
           pistes: int = 0) -> Answer:
    """pistes > 0 : mode « pistes » (au plus `pistes` éléments approchants, recherche élargie et diversifiée)."""
    if not groups:
        return Answer("Vous n'avez accès à aucun document de la base de connaissances. "
                      "Contactez AIC Informatique pour obtenir les droits.", [])
    if pistes:  # recherche plus large, et pas plus de 2 extraits par document pour couvrir des cas voisins
        hits = retrieve_multi(question, groups, store, embedder, max(k, multi_k), keywords, synonyms_file, llm,
                              max(reformulations, 4), max(k, multi_k) + 8, wider=True, per_file=2)
    else:
        hits = retrieve_multi(question, groups, store, embedder, k, keywords, synonyms_file, llm,
                              reformulations, multi_k)
    if not hits:
        if getattr(groups, "members", None):  # salon : la réponse est lue par tous ses membres
            return Answer("Je ne trouve pas cette information dans les documents que tous les membres de ce "
                          "salon peuvent lire. Si vous avez des droits plus larges, posez-moi la question "
                          "en message privé.", [])
        return Answer("Je ne trouve pas cette information dans les documents auxquels vous avez accès.", [])
    masked = 0
    if mask:
        hits, masked = mask_secrets(hits)

    def prompt_for(hs: list[Hit], with_user_context: bool = True) -> str:
        status = status_block(hs, facts, groups=groups)
        ctx = ""
        if user_context and with_user_context:  # mémoire de l'utilisateur : jamais transmise à Claude
            ctx = ("Mémoire de la conversation (ce que l'utilisateur ou les membres du salon ont demandé de retenir : "
                   "rôle, périmètre, sujet, préférences ; ce n'est PAS une source, ne le cite pas et n'en tire "
                   "aucune valeur) :\n"
                   f"{user_context}\n\n")
        return (f"Extraits :\n\n{format_context(hs)}\n\n" + (f"{status}\n\n" if status else "")
                + ctx + f"Question : {question}")

    def local(system: str, hs: list[Hit]) -> tuple[str, list[Hit]]:
        """Réponse du modèle local ; si la requête dépasse son contexte, nouvel essai avec moitié moins
        d'extraits et sans la mémoire de l'utilisateur."""
        try:
            return llm.chat([{"role": "system", "content": system}, {"role": "user", "content": prompt_for(hs)}]), hs
        except ModelError as e:
            if e.kind != "too_long" or len(hs) <= 2:
                raise
            short = hs[: max(2, len(hs) // 2)]
            log.warning("requête trop longue pour le modèle (%d extraits) : nouvel essai avec %d", len(hs), len(short))
            return llm.chat([{"role": "system", "content": system},
                             {"role": "user", "content": prompt_for(short, with_user_context=False)}]), short

    base_system = SYSTEM + (PISTES.format(max=pistes) if pistes else "")
    wants_claude = claude is not None and should_escalate(question)
    if not wants_claude:
        system = (SYSTEM + (LOCAL_ESCALATION if claude is not None else "")
                  + (PISTES.format(max=pistes) if pistes else ""))
        text, used = local(system, hits)
        if claude is None or ESCALATE_TOKEN not in text:
            return _finish(text.replace(ESCALATE_TOKEN, "").strip() or
                           "Je ne peux pas répondre de façon fiable à partir de ces documents.", used, "local", [],
                           masked=bool(masked))

    # --- Escalade vers Claude, sur extraits filtrés -------------------------------------------
    f = filter_hits(hits, claude.excluded_paths, claude.excluded_groups)
    if not f.hits:
        text, used = local(base_system, hits)
        return _finish(text, used, "local", ["Question complexe, mais les documents concernés sont sensibles : "
                                             "réponse produite en local uniquement."], masked=bool(masked))
    if notify:
        notify(f"Question complexe : je consulte Claude sur {len(f.hits)} extrait(s) filtré(s) "
               f"(mots de passe et documents sensibles retirés). Réponse dans 20 à 30 secondes environ…")
    claude.client.log(uid, len(question), f)
    try:
        text = claude.client.ask(base_system, prompt_for(f.hits, with_user_context=False))
    except Exception as e:
        log.warning("Claude indisponible (%s) : réponse locale", e)
        text, used = local(base_system, hits)
        return _finish(text, used, "local", ["Claude est indisponible : réponse produite en local."],
                       masked=bool(masked))
    notes = ["Réponse rédigée par Claude (Anthropic) à partir d'extraits filtrés."]
    if f.excluded:
        notes.append(f"{f.excluded} extrait(s) sensible(s) non transmis.")
    return _finish(text, f.hits, "claude", notes, masked=bool(masked))
