"""Стартовое наполнение: темы общего пула и источники новостей.

Заводится один раз при первом запуске, дальше правится админом из бота.
Ключевое слово со звездой в конце («уязвим*») ловит слова с любым окончанием,
без звезды — совпадение по слову целиком.
"""

DEFAULT_TOPICS = [
    {
        "slug": "linux",
        "title": "Линукс",
        "emoji": "🐧",
        "keywords": [
            "linux", "линукс", "ядр*", "kernel", "debian", "ubuntu", "fedora",
            "arch linux", "rhel", "red hat", "opensuse", "systemd", "gnome",
            "kde", "wayland", "x11", "дистрибутив*", "btrfs", "zfs", "glibc",
            "bash", "posix", "freebsd", "mesa", "grub", "apt", "dnf", "pacman",
        ],
    },
    {
        "slug": "devops",
        "title": "Девопс",
        "emoji": "🛠",
        "keywords": [
            "devops", "девопс", "kubernetes", "k8s", "docker", "containerd",
            "podman", "terraform", "opentofu", "ansible", "helm", "argocd",
            "gitlab", "jenkins", "ci/cd", "pipeline", "prometheus", "grafana",
            "observability", "sre", "nginx", "kafka", "оркестрац*", "деплой*",
            "мониторинг*", "инфраструктур*", "cloud", "aws", "облач*",
        ],
    },
    {
        "slug": "security",
        "title": "Безопасность",
        "emoji": "🔐",
        "keywords": [
            "security", "безопасност*", "уязвим*", "cve", "exploit", "эксплойт*",
            "0-day", "zero-day", "ransomware", "шифровальщик*", "malware",
            "вредонос*", "фишинг*", "phishing", "ботнет*", "botnet", "взлом*",
            "утечк*", "breach", "патч*", "patch tuesday", "backdoor", "бэкдор*",
            "ddos", "шифрован*", "антивирус*", "хакер*", "sandbox escape",
        ],
    },
    {
        "slug": "dev",
        "title": "Разработка",
        "emoji": "💻",
        "keywords": [
            "python", "golang", "rust", "javascript", "typescript", "java",
            "c++", "php", "kotlin", "swift", "react", "vue", "node.js",
            "django", "fastapi", "framework", "фреймворк*", "библиотек*",
            "релиз*", "release", "компилятор*", "compiler", "api", "sdk",
            "git", "github", "open source", "открытый код", "разработк*",
            "программист*", "рефакторинг*", "postgres", "sqlite", "база данных",
        ],
    },
    {
        "slug": "ai",
        "title": "AI",
        "emoji": "🤖",
        "keywords": [
            "ai", "ии", "искусственн* интеллект", "нейросет*", "нейронн* сет*",
            "llm", "gpt", "chatgpt", "claude", "gemini", "llama", "deepseek",
            "qwen", "mistral", "openai", "anthropic", "машинн* обучен*",
            "machine learning", "deep learning", "трансформер*", "генеративн*",
            "промпт*", "prompt", "инференс*", "агент*", "copilot", "diffusion",
        ],
    },
]

DEFAULT_SOURCES = [
    ("rss", "https://www.opennet.ru/opennews/opennews_all_utf.rss", "OpenNET"),
    ("rss", "https://habr.com/ru/rss/articles/?fl=ru", "Хабр"),
    ("rss", "https://www.phoronix.com/rss.php", "Phoronix"),
    ("rss", "https://lwn.net/headlines/newrss", "LWN"),
    ("rss", "https://news.ycombinator.com/rss", "Hacker News"),
    ("rss", "https://www.bleepingcomputer.com/feed/", "BleepingComputer"),
    ("rss", "https://feeds.feedburner.com/TheHackersNews", "The Hacker News"),
    ("rss", "https://xakep.ru/feed/", "Xakep.ru"),
    ("rss", "https://habr.com/ru/rss/hubs/infosecurity/articles/?fl=ru", "Хабр · Инфобез"),
    ("rss", "https://kubernetes.io/feed.xml", "Kubernetes Blog"),
    ("rss", "https://about.gitlab.com/atom.xml", "GitLab"),
    ("rss", "https://www.docker.com/feed/", "Docker"),
    ("rss", "https://openai.com/news/rss.xml", "OpenAI"),
    ("rss", "https://huggingface.co/blog/feed.xml", "Hugging Face"),
    ("rss", "https://dev.to/feed", "DEV Community"),
    ("rss", "https://github.blog/feed/", "GitHub Blog"),
]
