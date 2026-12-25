"""Local preset suggestions only. No prompt or repository text leaves this module."""
from __future__ import annotations

import os
import re
import stat
import unicodedata
from itertools import islice
from pathlib import Path

REASONS = {
    "coding": "The request calls for a software change or repair.",
    "audit": "The request calls for a review of risks, defects or test coverage.",
    "research": "The request involves evaluating evidence, sources or experimental results.",
    "hunt": "The request involves solving a puzzle or testing clues.",
}
QUESTIONS = {
    "coding": "Which behavior should change, and how should Pico verify it?",
    "audit": "Which area or risk should Pico inspect first?",
    "research": "Which claim should Pico check, and against what evidence?",
    "hunt": "Which clue or competing explanation should Pico test first?",
}
_AUDITS = {"audit", "audit-frontend", "audit-backend", "quick-audit"}
_HUNT = r"clues?|riddles?|puzzles?|treasure (?:hunt|investigation)|the hunt|enigmes?|chasse au tresor|la chasse|jeu de piste"
_RESEARCH = (r"literature|systematic review|meta analysis|research|papers?|publications?|datasets?|data analysis|"
             r"experiments?|hypothes[ie]s|statistic\w*|bibliograph\w*|litterature|etudes?|"
             r"experiences?|hypotheses?|donnees|publications? scientifiques|recherche scientifique")
_CHANGE = (r"fix|repair|implement|refactor|patch|debug|migrate|corrig(?:e|ez|er)|repar(?:e|ez|er)|"
           r"implement(?:e|ez|er)|refactoris(?:e|ez|er)|developp(?:e|ez|er)|migrer")
_BUILD = (r"(?:add|build|create|write|update|change|remove|creer?|ecri\w*|modifi\w*|ajout\w*) (?:\w+ ){0,3}"
          r"(?:code|feature|tests?|scripts?|cli|parser|api|endpoint|module|function|fonction\w*|ui|"
          r"interface|component|plugin|support|pagination|flag|button|bouton|widget|composant|page)")
_REVIEW = r"audit(?:s|er|e|ez|ing|ed)?|code review|revue de code"
_AUDIT = (r"review|inspect|security|vulnerabilit\w*|test coverage|"
          r"find (?:bugs|regressions|issues)|revue de code|revoi\w*|examin\w*|securite|failles?|risques?")
_VAGUE = (r"(?:please |peux tu |can you )?(?:help|improve|fix|check|investigate|look at|take a look|make|do|work on|analyze|solve|optimize|"
          r"ameliore\w*|aide\w*|corrige\w*|verifie\w*|analyse\w*|fais)"
          r"(?: (?:this|the|it|that|things|everything|repo|repository|project|better|work|bug|"
          r"moi|ca|tout|projet|depot|mieux|le|ce|cette|quelque|chose)){0,4}")


def _normalize(value: str) -> str:
    folded = unicodedata.normalize("NFKD", value.casefold())
    return " ".join(re.findall(r"[a-z0-9]+", "".join(c for c in folded if not unicodedata.combining(c))))


def _matches(pattern: str, text: str) -> bool:
    return bool(re.search(rf"\b(?:{pattern})\b", text))


def _intent(text: str) -> str | None:
    if text in REASONS:
        return text
    # An audit can mention repairs without requesting them. A requested repair
    # followed by a review still calls for implementation.
    change = re.sub(r"\b(?:do not|don t|ne pas|without|sans|ne) \w+|\b(?:a|the|this|that|proposed) (?:patch|fix|repair)\b", "", text)
    if _matches(_CHANGE, change):
        return "coding"
    if _matches(_HUNT + r"|(?:les|des|ces|aux|un|cet) indices?|pistes|resoudre la chasse", text):
        return "hunt"
    if _matches(_BUILD, change):
        return "coding"
    if _matches(_REVIEW, text):
        return "audit"
    if _matches(_RESEARCH + r"|published data|analy[sz]e (?:the )?data|compare (?:the )?sources", text):
        return "research"
    if _matches(_AUDIT, text):
        return "audit"
    return None


def _project(target: Path) -> tuple[str | None, str]:
    """Sample the root and two short introductions. Never execute Git or follow symlinks."""
    unknown = None, "There is too little local evidence to choose a working style."
    try:
        root = os.open(target, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            with os.scandir(root) as entries:
                names = {e.name.casefold(): e.name for e in islice(entries, 256)
                         if e.is_dir(follow_symlinks=False) or e.is_file(follow_symlinks=False)}
            samples = []
            for group in (("readme.md", "readme.rst", "readme.txt", "readme"), ("method.md", "methods.md")):
                name = next((names[k] for k in group if k in names), None)
                if name:
                    try:
                        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root)
                        try:
                            if stat.S_ISREG(os.fstat(fd).st_mode):
                                samples.append(_normalize(os.read(fd, 2048).decode("utf-8", "ignore")))
                        finally:
                            os.close(fd)
                    except OSError:
                        continue
            intro = " ".join(samples)
        finally:
            os.close(root)
    except OSError:
        return unknown
    if names.keys() & {"clues", "enigmes", "énigmes", "puzzles", "riddles"} or _matches(_HUNT, intro):
        return "hunt", "The project contains puzzle material or describes a treasure hunt."
    if names.keys() & {"notebooks", "experiments", "manuscript"} or any(n.endswith(".ipynb") for n in names):
        return "research", "The project contains notebooks, experiments or manuscript material."
    if _matches(_RESEARCH, intro):
        return "research", "The project introduction describes research materials."
    if names.keys() & {"audits", "findings", "security-reviews"} or _matches(r"security audits?|audit reports?", intro):
        return "audit", "The project contains audit material."
    if names.keys() & {"src", "package.json", "pyproject.toml", "cargo.toml", "go.mod", "pom.xml", "build.gradle"}:
        return "coding", "The project has a source directory or software build manifest."
    return unknown


def advise(target: Path, command: str = "", objective: str = "", saved: str | None = None) -> dict:
    """Suggest a project preset. Delivery permissions and model routing are independent."""
    command = command.lstrip("/").casefold()
    text = _normalize(objective[:8192])
    question = None
    if command in _AUDITS:
        preset, source, reason = "audit", "command", "The selected command requests an audit."
    elif command in {"plan-implementation", "update-agents"}:
        preset, source, reason = "coding", "command", "The selected command concerns implementation or project guidance."
    else:
        preset = _intent(text)
        if preset:
            source, reason = "prompt", REASONS[preset]
        else:
            if command == "initialize" or saved not in REASONS:
                preset, reason = _project(target)
                source = "project" if preset else "none"
            if not preset and saved in REASONS:
                preset, source, reason = saved, "saved", "This is the working style saved for this project."

        alternatives = re.split(r" (?:or|ou) ", text, maxsplit=1)
        if len(alternatives) == 2:
            first, second = map(_intent, alternatives)
            if first and second and first != second:
                return {"preset": None, "source": "prompt", "reason": "The request includes competing goals.",
                        "question": f"Which outcome should take priority, {first} or {second}?",
                        "alternatives": [first, second]}
        if not question and text and re.fullmatch(_VAGUE, text):
            question = QUESTIONS.get(preset, "Which part should Pico focus on, and what result would count as success?")
    return {"preset": preset, "reason": reason, "source": source, "question": question}
