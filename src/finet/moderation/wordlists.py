"""Embedded multi-language banword corpus for Fi.BayEvery."""
from __future__ import annotations

# Substantial moderation lists (profanity / insults / common chat abuse).
# Used as fallback when resources/banwords/*.txt are thin or missing.

DEFAULTS: dict[str, list[str]] = {
    "ru": [
        "хуй", "хуя", "хуе", "хуи", "хуё", "хуйня", "хуевый", "хуесос", "хуеплёт",
        "пизд", "пизда", "пиздец", "пиздюк", "пиздёж", "пиздить", "распиздяй",
        "бляд", "блядь", "блядина", "блядский", "блябуду", "бля",
        "ебан", "ебать", "ёбан", "ебаный", "ебанутый", "ебанат", "ебло", "еблан",
        "ёб", "ёба", "заеб", "заебал", "заебись", "наеб", "подъеб", "уебок", "уёбок",
        "мудак", "мудила", "мудозвон", "говнюк", "говно", "срать", "сраный",
        "сука", "сукин", "сучара", "падла", "падло", "мразь", "тварь", "стерва",
        "гандон", "гондон", "пидор", "пидар", "пидорас", "педик", "гомик",
        "дебил", "дебилка", "идиот", "кретин", "имбецил", "даун", "retard",
        "шлюха", "шалава", "путана", "проститутка", "выёбываться",
        "чмо", "чмошник", "лох", "лошок", "долбоёб", "долбоеб", "коноёб",
        "залупа", "манда", "мандовошка", "дрочить", "дрочер", "кончить",
        "насрать", "обоссать", "пошёл нахуй", "иди нахуй", "нахуй", "нахер",
        "ёбаный в рот", "в пизду", "похуй", "похеру", "охуеть", "охуел",
        "выеб", "отъебись", "отсоси", "соси", "отсосать",
        "урод", "уродка", "уродина", "гад", "гадина", "сволочь", "подонок",
        "скотина", "скот", "быдло", "жлоб", "гнида", "паразит", "крыса",
        "фашист", "нацист", "гитлер", "хохол", "москаль", "чурка", "хач",
        "ниггер", "нигер", "жид", "жидовский", "цыган", "педофил", "педоф",
        "насилие", "убить тебя", "смерть тебе", "террорист",
    ],
    "en": [
        "fuck", "fucker", "fucking", "fucked", "motherfucker", "mf", "wtf",
        "shit", "shitty", "bullshit", "horseshit", "dipshit", "shithead",
        "bitch", "bitches", "son of a bitch", "asshole", "arsehole", "asswipe",
        "cunt", "cunts", "twat", "pussy", "dick", "dickhead", "cock", "cockhead",
        "nigger", "nigga", "negro", "faggot", "fag", "dyke", "tranny",
        "bastard", "slut", "whore", "hoe", "skank", "cumslut",
        "retard", "retarded", "idiot", "moron", "imbecile", "dumbass", "stupidass",
        "piss", "pissed", "crap", "damn", "goddamn", "hell",
        "suck my", "blowjob", "handjob", "jerk off", "jack off", "masturbat",
        "rape", "rapist", "molest", "pedo", "paedo", "pedophile",
        "kill yourself", "kys", "die bitch", "go die", "neck yourself",
        "nazi", "hitler", "kkk", "white power", "gas the",
        "terrorist", "bomb threat", "school shooter",
        "cum", "semen", "anal", "oral sex", "porn", "hentai", "xxx",
        "stfu", "gtfo", "kys", "lmao fuck", "fuck off", "fuck you", "f u",
    ],
    "es": [
        "puta", "puto", "putas", "mierda", "cabron", "cabrón", "cabrona",
        "joder", "jodido", "coño", "cono", "gilipollas", "pendejo", "pendeja",
        "maricon", "maricón", "marica", "hijueputa", "hijo de puta", "hdp",
        "verga", "pito", "polla", "cojones", "culiado", "culero", "puto amo",
        "imbecil", "idiota", "estupido", "estúpido", "retrasado", "mongolo",
        "zorra", "perra", "ramera", "prostituta", "chingar", "chinga", "chingado",
        "pinche", "pendejo", "mamada", "mamón", "culero", "ojete",
        "negro de mierda", "sudaca", "indio", "fascista", "nazi",
        "matar", "suicidate", "mátate", "pedofilo", "violador",
    ],
    "fr": [
        "putain", "pute", "salope", "connard", "connasse", "enculé", "encule",
        "merde", "bordel", "nique", "niquer", "niqué", "foutre", "bite", "couille",
        "pd", "pédé", "pede", "tapette", "gouine", "trouduc", "trou du cul",
        "fils de pute", "fdp", "enfoiré", "salaud", "salopard", "abruti",
        "débile", "crétin", "imbécile", "con", "conne", "batard", "bâtard",
        "chier", "chiant", "branleur", "branler", "suce", "sucer",
        "nazi", "hitler", "négro", "negro", "bougnoule", "sale arabe",
        "pédophile", "violeur", "suicide toi", "va mourir",
    ],
    "de": [
        "scheisse", "scheiße", "arschloch", "arsch", "fotze", "hurensohn",
        "wichser", "fick", "ficken", "gefickt", "schlampe", "hure", "nutte",
        "schwuchtel", "schwul", "drecksau", "idiot", "vollidiot", "depp",
        "miststück", "bastard", "dreckskerl", "pisser", "spast", "mongo",
        "nazi", "hitler", "heil", "kanake", "neger", "nigger",
        "vergewaltiger", "pädophil", "pedophil", "töt dich", "kill dich",
    ],
    "uk": [
        "хуй", "пізда", "пизд", "бляд", "блядь", "сука", "мудак", "дебіл",
        "йовбаний", "єбать", "єбаний", "підор", "підар", "гандон", "мразь",
        "дідько", "срака", "говнюк", "курва", "шлюха", "виродок", "тварюка",
        "ідіот", "кретин", "даун", "чмо", "лох", "виродок", "падло",
        "москаль", "кацап", "хохол", "фашист", "нацист", "педофіл",
    ],
    "be": [
        "хуй", "пізда", "бляд", "сука", "мудак", "дзібіл", "ідіёт",
        "гандон", "мразь", "падла", "шлюха", "курва", "підар", "підор",
        "гаўнюк", "срака", "выеб", "нахуй", "пашоў", "тварь",
    ],
    "kk": [
        "қотақ", "щет", "щешеңді", "ақмақ", "долы", "қатынас", "жексұрын",
        "шошқа", "ит", "мал", "ессіз", "ақымақ", "жалған", "сорлы",
        "өкінішті", "нацист", "фашист", "өзін өлтір",
    ],
    "uz": [
        "qo'toq", "ahmoq", "harom", "jinni", "ko't", "sikish", "sikin",
        "onangni", "otangni", "bloody", "axmoq", "telba", "it", "cho'chqa",
        "fahisha", "fohisha", "nazi", "terrorizm",
    ],
    "hy": [
        "բլյադ", "հուլ", "շուն", "հիմար", "ապուշ", "անասուն", "պոռնիկ",
        "սրիկա", "գոմեշ", "թափթփուկ", "ֆաշիստ", "նացիստ",
    ],
    "ka": [
        "გაიჯვი", "შენი დედა", "დებილი", "იდიოტი", "ნაბოზვარი", "ყლე",
        "პიდარასი", "პიდარი", "ძუ", "მრწემს", "ფაშისტი", "ნაცისტი",
    ],
    "zh": [
        "操", "妈的", "傻逼", "傻B", "傻叉", "混蛋", "王八蛋", "去死",
        "他妈的", "你妈", "尼玛", "卧槽", "我靠", "屌", "鸡巴", "屁眼",
        "婊子", "妓女", "白痴", "智障", "脑残", "废物", "垃圾",
        "操你", "日你", "草泥马", "法克", "纳粹", "希特勒", "死全家",
    ],
    "ja": [
        "くそ", "クソ", "ばか", "バカ", "アホ", "死ね", "くたばれ",
        "きもい", "キモい", "うざい", "うざ", "てめえ", "てめぇ",
        "ちんこ", "まんこ", "セックス", "やりまん", "ビッチ",
        "カス", "ゴミ", "殺す", "しばく", "ナチス", "障害者",
    ],
    "pt": [
        "porra", "merda", "caralho", "puta", "puto", "viado", "fdp",
        "filho da puta", "buceta", "cu", "cacete", "arrombado", "otario",
        "otário", "idiota", "imbecil", "retardado", "vagabunda", "vadia",
        "gozar", "foder", "foda-se", "pqp", "vsf", "tnc", "nazi", "hitler",
    ],
    "it": [
        "cazzo", "merda", "puttana", "stronzo", "vaffanculo", "fanculo",
        "troia", "mignotta", "coglione", "bastardo", "figa", "fica",
        "culattone", "finocchio", "ricchione", "idiota", "cretino", "deficiente",
        "porco", "dio cane", "porcodio", "madonna", "nazi", "hitler",
        "ammazzati", "muori", "pedofilo",
    ],
    "pl": [
        "kurwa", "chuj", "pierdol", "pierdolić", "jebać", "jebany", "jebana",
        "debil", "idiota", "suka", "dziwka", "cipa", "dupek", "dupa",
        "spierdalaj", "wypierdalaj", "zajebisty", "pojebany", "szmata",
        "pedał", "ciota", "huj", "kutas", "nazi", "hitler", "pedofil",
    ],
    "tr": [
        "amk", "amına", "siktir", "sikeyim", "orospu", "piç", "göt",
        "götveren", "yarrak", "taşak", "amcık", "kahpe", "sürtük",
        "salak", "aptal", "gerizekalı", "mal", "ibne", "top",
        "ananı", "babanı", "nazi", "öldür", "intihar",
    ],
}


def ensure_banword_files(banwords_dir) -> int:
    """Write/merge DEFAULTS into resources/banwords/*.txt. Returns total words."""
    from pathlib import Path

    banwords_dir = Path(banwords_dir)
    banwords_dir.mkdir(parents=True, exist_ok=True)
    total = 0
    for lang, words in DEFAULTS.items():
        path = banwords_dir / f"{lang}.txt"
        existing: set[str] = set()
        if path.exists():
            for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
                w = line.split("#")[0].strip()
                if w:
                    existing.add(w)
        merged = sorted(existing | {w.strip() for w in words if w.strip()})
        path.write_text("\n".join(merged) + "\n", encoding="utf-8")
        total += len(merged)
    return total
