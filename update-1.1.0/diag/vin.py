"""Расшифровка VIN Subaru: производитель, кузов/модель, модельный год."""

WMI = {"JF1": "Subaru, Япония", "JF2": "Subaru, Япония (кроссоверы)", "4S3": "Subaru, США (завод в Индиане)",
       "4S4": "Subaru, США (завод в Индиане)", "JF3": "Subaru, Япония", "JF4": "Subaru, Япония"}
BODY = {
    "BE": "Legacy (седан) 1998–2004", "BH": "Legacy / Outback (универсал) 1998–2004",
    "BL": "Legacy (седан) 2003–2009", "BP": "Legacy / Outback (универсал) 2003–2009",
    "BM": "Legacy (седан) 2009–2014", "BR": "Legacy / Outback 2009–2014",
    "BN": "Legacy (седан) 2014–2019", "BS": "Outback 2014–2019", "BT": "Outback 2019+",
    "SF": "Forester 1997–2002", "SG": "Forester 2002–2008", "SH": "Forester 2008–2013",
    "SJ": "Forester 2012–2018", "SK": "Forester 2018+",
    "GD": "Impreza (седан) 2000–2007", "GG": "Impreza (универсал) 2000–2007",
    "GE": "Impreza (седан) 2007–2011", "GH": "Impreza / Impreza XV (хэтчбек) 2007–2011",
    "GR": "Impreza WRX STI (хэтчбек) 2007–2014", "GV": "Impreza WRX STI (седан) 2010–2014",
    "GJ": "Impreza (седан) 2011–2016", "GP": "Impreza / XV 2011–2017",
    "GK": "Impreza (седан) 2016+", "GT": "Impreza / XV 2016+",
    "VA": "WRX / WRX STI 2014–2021", "VM": "Levorg 2014–2020", "YA": "Exiga 2008–2018",
    "WX": "Tribeca 2005–2014", "ZC": "BRZ 2012–2020",
}
YEARS = dict(zip("123456789", range(2001, 2010)))
YEARS.update(zip("ABCDEFGHJKLMNPRSTVWX", range(2010, 2030)))
YEARS["Y"] = 2000


def decode(vin):
    vin = (vin or "").strip().upper()
    if len(vin) != 17 or any(c in vin for c in "IOQ") or not vin.isalnum():
        return None
    info = {"maker": WMI.get(vin[:3]), "model": BODY.get(vin[3:5]), "year": YEARS.get(vin[9]),
            "body": vin[3:5]}
    if not info["maker"] and not info["model"]:
        return None
    parts = [info["model"] or ("кузов " + info["body"])]
    if info["year"]:
        parts.append("модельный год по VIN: %d" % info["year"])
    if info["maker"]:
        parts.append(info["maker"])
    info["text"] = " · ".join(parts)
    return info
