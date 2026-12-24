"""Розпізнавання алергенів за назвами інгредієнтів.

Правило одне: краще зайва позначка, ніж пропущена. Тому кожен алерген — це набір коренів українською
та мовами інтерфейсу (імпортований рецепт часто англійською), а винятки лише для назв, які точно
не містять алергену: «сироп» — не сир, «кокосове молоко» — не молоко, «мускатний горіх» — не горіх.
"""
import re

# Прибираємо зі складу назви, що лише звучать як алерген
_NOT_ALLERGEN = {
    "молоко": r"\b(кокосов|мигдальн|вівсян|соєв|рисов|рослинн)\w* (молок|вершк|йогурт)\w*|"
              r"\b(арахісов|кокосов|оливков|кунжутн|соняшников|горіхов|какао)\w*[ -]масл\w*|масл\w* какао|"
              r"\b(peanut|almond|cashew|nut|cocoa|apple|shea) butter\b|\b(coconut|almond|oat|soy|rice) (milk|cream|yogh?urt)\b|"
              r"cream of tartar|\bbutter(nut| beans?| lettuce)\b|"
              r"\blait (de coco|d.amandes?|d.avoine|de soja)\b|\bbeurre de (cacahu\w+|cacao)\b|"
              r"\blatte di (cocco|mandorl\w+|avena|soia|riso)\b|\bburro di (arachidi|cacao)\b|"
              r"\b(kokos|mandel|hafer|soja|reis)milch\b|\b(erdnuss|kakao)butter\b",
    "яйця": r"білокач\w*",
    "риба": r"рибай\w*",
    "горіхи": r"мускатн\w* горіх\w*|горіх\w* мускатн\w*|\bnoix de (coco|muscade)\b|\bnoci? moscata\b|\bmuskatn[uü]ss\w*|\bkokosn[uü]ss\w*",
    "мед": r"медальйон\w*|медуз\w*",
    "кунжут": r"$^",
    "морепродукти": r"$^",
}
_ROOTS = {
    "горіхи": r"горіх|фундук|мигдал|кешью|арахіс|фісташ|пекан|макадамі|марципан|нутел|праліне|"
              r"\bnuts?\b|walnut|hazelnut|almond|cashew|peanut|pistach|pecan|macadamia|marzipan|praline|nutella|"
              r"\bnoix\b|noisette|amande|cacahu|\bnoc[ei]\b|nocciol|mandorl|arachid|n[uü]ss(e|en)?\b|mandel",
    "молоко": r"молок|молоч|вершк|сметан|йогурт|кефір|ряжанк|простокваш|маслянк|айран|"
              r"\bсир(?!оп|овин|ов.ял|ий\b|ого\b|их\b|а\b|е\b|і\b|ої\b|ою\b)|творо[гж]|рікот|бринз|"
              r"\bмасл(о|а|ом|і)\b|пармезан|моцарел|маскарпоне|горгонзол|камамбер|\bбрі\b|\bфет(а|и|і|у|ою)\b|гауд|чедер|дорблю|"
              r"\bкрем\b|\bкрему\b|пудинг|згущ|морозив|"
              r"milk|butter|cream|crème|cheese|yogh?urt|kefir|ricotta|mozzarella|parmesan|mascarpone|feta|cheddar|\bghee\b|custard|"
              r"\blait\b|beurre|fromage|yaourt|\blatte\b|\bburro\b|\bpanna\b|formaggi|parmigian|milch|sahne|\bkäse|quark|joghurt",
    "яйця": r"яйц|яєц|яєч|жовт(ок|к)|\bбіл(ок|ка|ки|ків|ками)\b|майонез|меренг|\bбезе\b|"
            r"\beggs?\b|yolk|mayo|meringue|\b(œ|oe)ufs?\b|\buov[ao]\b|maionese|\bei\b|\beier|eigelb|eiwei[sß]",
    "риба": r"\bриб|лосос|сьомг|форел|\bікр|тунец|тунц|оселед|тріск|мінта|\bхек|скумбр|судак|дорадо|сибас|анчоус|сардин|шпрот|"
            r"кільк|короп|щук|палтус|камбал|вугор|сурімі|крабов\w* паличк|"
            r"\bfish|salmon|tuna|trout|\bcod\b|anchov|sardine|mackerel|herring|haddock|halibut|caviar|worcester|surimi|"
            r"poisson|saumon|\bthon\b|truite|cabillaud|anchois|\bpesce|salmone|\btonno|\btrota|merluzzo|acciug|"
            r"fisch\b|lachs|forelle|kabeljau|hering|sardelle",
    "морепродукти": r"кревет|кальмар|міді[їйя]|\bкраб|устриц|восьминіг|гребінц|лобстер|\bомар|лангустин|морепродукт|\bрак(и|ів)\b|"
                    r"shrimp|prawn|squid|calamar|mussel|\bcrab|oyster|\bclams?\b|scallop|lobster|octopus|seafood|"
                    r"crevette|\bmoules?\b|huître|homard|fruits de mer|gamber|cozze|vongol|granchi|frutti di mare|"
                    r"garnele|muschel|krabbe|tintenfisch|hummer\b|meeresfr",
    "мед": r"\bмед(\b|у\b|ом\b|ов)|\bhoney\b|\bmiele?\b|honig",
    "кунжут": r"кунжут|тахін|хумус|sesam|sésam|tahin|hummus",
}
_FIND = {name: re.compile(rx, re.I) for name, rx in _ROOTS.items()}
_SKIP = {name: re.compile(rx, re.I) for name, rx in _NOT_ALLERGEN.items()}


def found_in(name: str, text: str) -> bool:
    """Чи є алерген name у назвах інгредієнтів text (рядок у нижньому регістрі)."""
    rx = _FIND.get(name)
    return bool(rx and rx.search(_SKIP[name].sub(" ", text) if name in _SKIP else text))
