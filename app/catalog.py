from decimal import Decimal
from sqlalchemy import select
from sqlalchemy.orm import Session
from .models import SoftwareVersion

# (family, name, sort_order, release_year, machines, демо-цена EUR — актуализировать!)
KNOWN_VERSIONS = [
    ("WinCut", "WinCut (ранние 3.x–4.x)", 10, "~2004", "Пильные центры SCM/Gabbiani 2000-х", "900.00"),
    ("WinCut", "WinCut 5.4.3", 20, "~2008", "SCM/Gabbiani (демо на главной)", "900.00"),
    ("WinCut", "WinCut 6", 30, "", "SCM/Gabbiani", "950.00"),
    ("WinCut", "WinCut 7", 40, "", "SCM/Gabbiani", "950.00"),
    ("WinCut", "WinCut 8", 50, "", "SCM/Gabbiani Sigma", "1000.00"),
    ("WinCut", "WinCut 9", 60, "", "SCM/Gabbiani Sigma", "1000.00"),
    ("WinCut", "WinCut 10", 70, "", "SCM/Gabbiani Sigma", "1100.00"),
    ("WinCut", "WinCut 11", 80, "", "SCM/Gabbiani Sigma/Galaxy", "1100.00"),
    ("WinCut", "WinCut 12", 90, "", "Gabbiani Galaxy T3; Windows 10/11", "1200.00"),
    ("WinCut Plus", "WinCut Plus", 100, "", "Интеграция .prg/.mix", "1800.00"),
    ("maestro (последующие)", "maestro cut", 110, "2017+", "Обратная совместимость с WinCut", "1500.00"),
    ("maestro (последующие)", "maestro active cut", 120, "", "Актуальная линейка SCM", "1500.00"),
    ("По запросу", "Последующая версия (запрос)", 900, "", "Новые версии SCM Group — после проверки", "900.00"),
]

def seed_catalog(db: Session) -> None:
    for family, name, sort, year, machines, price in KNOWN_VERSIONS:
        v = db.scalar(select(SoftwareVersion).where(SoftwareVersion.name == name))
        if v is None:
            db.add(SoftwareVersion(name=name, family=family, sort_order=sort,
                                   release_year=year, machines=machines, price=Decimal(price),
                                   description="Совместимость уточняется перед оформлением."))
        else:
            v.family, v.sort_order = family, sort
            if not v.release_year: v.release_year = year
            if not v.machines: v.machines = machines
    db.commit()
