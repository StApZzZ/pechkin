"""Теги новости: технологии, методологии, инструменты, роли.

Тема — крупная корзина («Девопс»), и в неё валится всё подряд. Тег — второй,
мелкий уровень: по нему собирается выпуск «только мой стек» и по нему же
скрывается неинтересное прямо во время листания ленты.

Словарь не фиксированный: теги предлагает ИИ при разборе новости, а этот модуль
приводит их к канону. Без нормализации `k8s`, `K8S` и `Kubernetes` разъедутся в
три разных фильтра, и «скрыть kubernetes» перестанет работать на второй же
новости. Поэтому здесь всё, что превращает свободную строку в общий для всех
идентификатор; работа с базой — в app/db/repo.py.
"""
import re
import unicodedata

# Виды тегов. Порядок задаёт порядок разделов в списках бота.
KINDS: dict[str, tuple[str, str]] = {
    "tech": ("Технологии", "🧪"),
    "tool": ("Инструменты", "🧰"),
    "method": ("Методологии", "📐"),
    "role": ("Роли", "👥"),
}
DEFAULT_KIND = "tech"

MAX_SLUG = 40
MAX_TITLE = 48
MIN_SLUG = 2

# Символы, которые остаются в slug: латиница, цифры, кириллица и три знака,
# без которых половина названий перестаёт быть собой (c++, c#, node.js).
_KEEP_RE = re.compile(r"[^0-9a-zа-яё+#.]+")
_TRIM_RE = re.compile(r"^[-.]+|[-.]+$")

# Синонимы → канон. Список короткий намеренно: сюда попадает только то, что
# ИИ действительно возвращает вперемешку, а не весь мыслимый ИТ-словарь.
ALIASES: dict[str, str] = {
    "k8s": "kubernetes", "кубернетес": "kubernetes", "куб": "kubernetes",
    "golang": "go", "go-lang": "go",
    "js": "javascript", "node": "nodejs", "node.js": "nodejs", "nodejs": "nodejs",
    "ts": "typescript",
    "py": "python", "python3": "python",
    "postgresql": "postgres", "psql": "postgres",
    "ml": "machine-learning", "машинное-обучение": "machine-learning",
    "llms": "llm", "большие-языковые-модели": "llm", "нейросети": "llm",
    "ai": "ии", "artificial-intelligence": "ии",
    "infosec": "безопасность", "security": "безопасность",
    "cybersecurity": "безопасность", "кибербезопасность": "безопасность",
    "devsecops": "devsecops", "ci-cd": "ci/cd", "cicd": "ci/cd", "ci": "ci/cd",
    "iac": "infrastructure-as-code",
    "k8s-operator": "kubernetes", "docker-compose": "docker",
    "gh": "github", "gl": "gitlab",
    "dotnet": "dotnet", ".net": "dotnet", "net": "dotnet",
    "c-sharp": "c#", "csharp": "c#", "cpp": "c++", "c-plus-plus": "c++",
    "rustlang": "rust", "линукс": "linux", "ядро-linux": "linux-kernel",
    "sre-инженер": "sre", "девопс": "devops", "devops-инженер": "devops",
    "разработчик": "developer", "программист": "developer", "dev": "developer",
    "backend-разработчик": "backend", "frontend-разработчик": "frontend",
    "аналитик-данных": "data-analyst", "дата-инженер": "data-engineer",
    "тестировщик": "qa", "qa-инженер": "qa", "quality-assurance": "qa",
    "системный-администратор": "sysadmin", "админ": "sysadmin",
    "архитектор": "architect", "техлид": "tech-lead",
    "teamlead": "team-lead", "тимлид": "team-lead",
    "продакт": "product-manager", "продакт-менеджер": "product-manager",
}

# Слишком общие, чтобы фильтровать: такой тег стоит почти на всём и как фильтр
# бесполезен, а список тегов замусоривает.
STOP: frozenset[str] = frozenset({
    "it", "ит", "технологии", "технология", "новости", "новость", "статья",
    "обзор", "релиз", "обновление", "software", "hardware", "tech", "news",
    "компьютер", "интернет", "сеть", "программа", "приложение", "сервис",
    "разработка", "программирование", "код", "coding", "development",
    "software-development", "computer", "digital", "цифровой", "прочее",
    "другое", "разное", "общее", "general", "other", "misc",
})

# Красивое написание для тегов, где канон и вид расходятся.
TITLES: dict[str, str] = {
    "kubernetes": "Kubernetes", "docker": "Docker", "postgres": "PostgreSQL",
    "nodejs": "Node.js", "javascript": "JavaScript", "typescript": "TypeScript",
    "python": "Python", "go": "Go", "rust": "Rust", "java": "Java",
    "c++": "C++", "c#": "C#", "dotnet": ".NET", "php": "PHP", "ruby": "Ruby",
    "llm": "LLM", "ии": "ИИ", "machine-learning": "Machine Learning",
    "ci/cd": "CI/CD", "devops": "DevOps", "devsecops": "DevSecOps",
    "sre": "SRE", "qa": "QA", "linux": "Linux", "linux-kernel": "Ядро Linux",
    "github": "GitHub", "gitlab": "GitLab", "terraform": "Terraform",
    "ansible": "Ansible", "grafana": "Grafana", "prometheus": "Prometheus",
    "безопасность": "Безопасность", "sysadmin": "Системный администратор",
    "developer": "Разработчик", "architect": "Архитектор",
    "tech-lead": "Техлид", "team-lead": "Тимлид",
    "product-manager": "Продакт-менеджер", "data-engineer": "Дата-инженер",
    "data-analyst": "Аналитик данных", "backend": "Бэкенд",
    "frontend": "Фронтенд", "infrastructure-as-code": "Infrastructure as Code",
}


def normalize(name: str) -> str | None:
    """Свободная строка от ИИ → канонический slug. None — тег не годится."""
    text = unicodedata.normalize("NFKC", str(name or "")).strip().lower()
    text = text.replace("ё", "е").lstrip("#@")
    # пробелы, подчёркивания и слэши — это дефисы, прочее лишнее выкидываем
    text = _KEEP_RE.sub("-", text)
    text = re.sub(r"-{2,}", "-", text).strip("-")
    text = _TRIM_RE.sub("", text)
    if not text:
        return None
    text = ALIASES.get(text, text)
    if len(text) < MIN_SLUG or len(text) > MAX_SLUG:
        return None
    if text in STOP or text.isdigit():
        return None
    return text


def kind_of(raw: str) -> str:
    """Вид тега из ответа ИИ; неизвестное — «технологии»."""
    value = str(raw or "").strip().lower()
    if value in KINDS:
        return value
    return {
        "technology": "tech", "технология": "tech", "технологии": "tech",
        "methodology": "method", "методология": "method",
        "методологии": "method", "practice": "method", "практика": "method",
        "инструмент": "tool", "инструменты": "tool", "product": "tool",
        "роль": "role", "роли": "role", "profession": "role",
    }.get(value, DEFAULT_KIND)


def title_for(slug: str, raw: str = "") -> str:
    """Как показывать тег человеку."""
    known = TITLES.get(slug)
    if known:
        return known
    name = " ".join(str(raw or "").split())[:MAX_TITLE].strip("#@ ")
    if not name or normalize(name) != slug:
        name = slug.replace("-", " ")
    return name[:MAX_TITLE]


def kind_title(kind: str) -> str:
    title, emoji = KINDS.get(kind, KINDS[DEFAULT_KIND])
    return f"{emoji} {title}"


def label(slug: str, title: str = "") -> str:
    return title or title_for(slug)


def parse(entries, limit: int) -> list[tuple[str, str, str]]:
    """Ответ ИИ → [(slug, title, kind)] без повторов, не длиннее limit.

    Принимает и список строк, и список объектов {name, kind}: модели, оставшись
    без строгой схемы, возвращают то одно, то другое, а ронять из-за этого весь
    разбор новости незачем.
    """
    out: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for entry in entries if isinstance(entries, list) else []:
        if isinstance(entry, dict):
            raw, kind = entry.get("name") or entry.get("tag") or "", entry.get("kind")
        else:
            raw, kind = entry, ""
        slug = normalize(raw)
        if slug is None or slug in seen:
            continue
        seen.add(slug)
        out.append((slug, title_for(slug, str(raw)), kind_of(kind)))
        if len(out) >= max(0, limit):
            break
    return out
