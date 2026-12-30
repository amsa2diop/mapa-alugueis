"""Coletor de anúncios de aluguel (Rio de Janeiro + Niterói).

Fontes:
  - QuintoAndar: API pública de busca do site (completa a cada execução).
  - VivaReal (mesma base do ZAP): API "glue" do site. A cada hora busca os mais
    novos; a cada FULL_SWEEP_HORAS faz uma varredura completa para tirar os
    anúncios que saíram do ar.
  - OLX: melhor esforço. Tenta abrir a listagem uma vez; se o site bloquear
    (desafio anti-robô), desiste nessa rodada e mantém os dados anteriores.

Saída: dados/anuncios.json (estado) e site/dados.js (lido pela página do mapa).
"""
import json, os, re, sys, time, random, unicodedata, urllib.request, urllib.parse, traceback
from datetime import datetime, timezone, timedelta
from pathlib import Path

# ---------------- configuração ----------------
TOTAL_MAX = 200_000       # praticamente sem teto (só descarta preço absurdo); o filtro fica na página
MAX_FOTOS = 80          # todas as fotos; o site leva 4 no arquivo principal e o resto sob demanda
AREA_MIN = 0              # sem mínimo na coleta; o filtro de área fica na página
FULL_SWEEP_HORAS = 6      # VivaReal: varredura completa a cada N horas
OLX_VALIDADE_HORAS = 24 * 3   # OLX e Imovelweb: somem do mapa se não aparecerem na varredura diária (3 dias de folga)
CIDADES_OK = {"rio de janeiro", "niteroi"}

BASE = Path(__file__).resolve().parent
DADOS = BASE / "dados"
SITE = BASE / "site"
ESTADO = DADOS / "anuncios.json"
GEOCACHE = DADOS / "geocache.json"
META = DADOS / "meta.json"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"

def agora():
    return datetime.now(timezone.utc)

def iso(dt):
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")

def sem_acento(s):
    return "".join(c for c in unicodedata.normalize("NFD", s or "") if unicodedata.category(c) != "Mn").lower().strip()

LOGFILE = DADOS / "coletor.log"

def log(*a):
    linha = " ".join([datetime.now().strftime("%Y-%m-%d %H:%M:%S")] + [str(x) for x in a])
    if sys.stdout:  # sob pythonw (agendador) não há console
        print(linha, flush=True)
    try:
        DADOS.mkdir(exist_ok=True)
        if LOGFILE.exists() and LOGFILE.stat().st_size > 2_000_000:
            LOGFILE.replace(LOGFILE.with_suffix(".log.1"))
        with LOGFILE.open("a", encoding="utf-8") as f:
            f.write(linha + "\n")
    except Exception:
        pass

def http_json(url, headers=None, tentativas=3):
    h = {"User-Agent": UA, "Accept": "application/json"}
    h.update(headers or {})
    for t in range(tentativas):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=40) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code in (400, 404) or t == tentativas - 1:
                raise
        except Exception:
            if t == tentativas - 1:
                raise
        time.sleep(3 * (t + 1))

def num(x):
    try:
        return float(x) if x not in (None, "") else 0.0
    except (TypeError, ValueError):
        return 0.0

def carregar(p, padrao):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return padrao

def salvar(p, obj):
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)

def tipo_imovel(texto):
    """'Apartamento', 'Casa' ou None (comercial, terreno, quarto etc. ficam de fora)."""
    t = sem_acento(texto or "").replace("_", " ")
    if not t:
        return "Apartamento"
    if "comerc" in t or "office" in t or "sala" in t.split() or "loja" in t:
        return None
    if any(k in t for k in ("apart", "penthouse", "cobertura", "flat", "kitnet", "kitinete", "studio", "loft",
                            "conjugado", "duplex", "triplex")):
        return "Apartamento"
    if any(k in t for k in ("casa", "home", "sobrado", "village", "two story", "house", "condominium")):
        return "Casa"
    return None

# ---------------- QuintoAndar ----------------
QA_URL = "https://apigw.prod.quintoandar.com.br/house-listing-search/v2/search/list"
QA_CAMPOS = ["id", "location", "rent", "totalCost", "iptuPlusCondominium", "condominium", "iptu", "area",
             "bedrooms", "bathrooms", "parkingSpots", "address", "neighbourhood", "regionName", "city", "type",
             "imageList", "isFurnished", "shortRentDescription", "listingTags", "amenities"]

def coletar_quintoandar():
    base = [(f"fields[{i}]", f) for i, f in enumerate(QA_CAMPOS)] + [
        ("context.deviceId", "buscador-local"), ("context.listShowing", "true"), ("context.mapShowing", "true"),
        ("context.numPhotos", "1"), ("context.isSSR", "false"), ("filters.businessContext", "RENT"),
        ("filters.location.coordinate.lat", "-22.92"), ("filters.location.coordinate.lng", "-43.30"),
        ("filters.location.viewport.east", "-42.95"), ("filters.location.viewport.north", "-22.74"),
        ("filters.location.viewport.south", "-23.10"), ("filters.location.viewport.west", "-43.80"),
        ("filters.location.countryCode", "BR"),
        # o "custo total" do QuintoAndar inclui seguro e taxa; buscamos com folga e filtramos depois
        ("filters.priceRange[0].costType", "TOTAL_COST"), ("filters.priceRange[0].range.min", "0"),
        ("filters.priceRange[0].range.max", str(TOTAL_MAX + 500)),
        ("filters.availability", "ANY"), ("filters.occupancy", "ANY"),
        ("filters.houseSpecs.houseTypes[0]", "APARTMENT"), ("filters.houseSpecs.houseTypes[1]", "HOUSE"),
        ("filters.origin", "HYBRID"),  # sem filtro de área no site: anúncios sem metragem também vêm
    ]
    hdr = {"Origin": "https://www.quintoandar.com.br", "Referer": "https://www.quintoandar.com.br/"}
    itens, offset, total = [], 0, None
    while True:
        q = base + [("pagination.pageSize", "500"), ("pagination.offset", str(offset))]
        d = http_json(QA_URL + "?" + urllib.parse.urlencode(q), hdr)
        hits = d["hits"]["hits"]
        total = d["hits"]["total"]["value"]
        for h in hits:
            s = h["_source"]
            loc = s.get("location") or {}
            if not loc.get("lat"):
                continue
            aluguel = num(s.get("rent"))
            condo, iptu = max(0, num(s.get("condominium"))), max(0, num(s.get("iptu")))   # -1 = não informado
            if not condo and not iptu:  # fallback: só veio a soma
                condo = max(0, num(s.get("iptuPlusCondominium")))
            marcas = (h.get("fields") or {}).get("listingTags") or []
            fotos = [f"https://www.quintoandar.com.br/img/med/{f}" for f in (s.get("imageList") or [])[:MAX_FOTOS]]
            tipo = tipo_imovel(s.get("type"))
            if not tipo:
                continue
            itens.append({
                "id": f"qa-{s['id']}", "fonte": "QuintoAndar", "tipo": tipo,
                "url": f"https://www.quintoandar.com.br/imovel/{s['id']}/alugar",
                "lat": loc["lat"], "lng": loc["lon"], "aprox": False,
                "aluguel": aluguel, "condominio": condo, "iptu": iptu,
                "total": aluguel + condo, "total_site": num(s.get("totalCost")), "fotos": fotos,
                "area": num(s.get("area")), "quartos": int(num(s.get("bedrooms"))),
                "banheiros": int(num(s.get("bathrooms"))), "vagas": int(num(s.get("parkingSpots"))),
                "bairro": s.get("neighbourhood") or s.get("regionName") or "",
                "cidade": s.get("city") or "", "endereco": s.get("address") or "",
                "mobiliado": bool(s.get("isFurnished")),
                "descricao": (s.get("shortRentDescription") or "").strip(), "sinais": sinais_de(s.get("amenities"), True),
                # ainda ocupado, mas já anunciado: o "disponível em breve" do QuintoAndar
                "em_breve": "RENT_ON_TERMINATION" in marcas,
            })
        offset += len(hits)
        if not hits or offset >= total:
            break
        time.sleep(1.5)
    log(f"QuintoAndar: {len(itens)} anúncios (API informou {total})")
    return itens

# ---------------- telefones ----------------
def norm_tel(t):
    """Número brasileiro só com DDD + número (10 ou 11 dígitos), sem 0, 55 ou código de operadora."""
    d = re.sub(r"\D", "", str(t or ""))
    if len(d) in (12, 13) and d.startswith("55"):
        d = d[2:]
    d = d.lstrip("0")
    if len(d) > 11:
        d = d[-11:] if d[-9] == "9" else d[-10:]
    if len(d) not in (10, 11) or not ("11" <= d[:2] <= "99"):
        return ""
    return d

_TEL_RE = re.compile(r"(?<!\d)(?:\+?55[\s.-]?)?\(?\s*0?([1-9]\d)\s*\)?[\s.-]*(9\s?\d{4}|[2-5]\d{3})[\s.-]?(\d{4})(?!\d)")

def tel_do_texto(txt):
    """Telefone escrito na descrição. Só aceita celular (9xxxx-xxxx) ou número com DDD entre parênteses,
    para não confundir com preço, área ou código do anúncio."""
    for m in _TEL_RE.finditer(txt or ""):
        if "(" in m.group(0) or m.group(2).replace(" ", "").startswith("9") and len(m.group(2).replace(" ", "")) == 5:
            t = norm_tel("".join(m.groups()).replace(" ", ""))
            if t:
                return t
    return ""

_CONTATO_SITES = {}
def contato_do_site(site):
    """WhatsApp e telefone que a imobiliária mostra no próprio site (uma leitura por rodada)."""
    if site not in _CONTATO_SITES:
        zap = tel = ""
        try:
            h = _get_html(site)
            m = re.search(r"(?:wa\.me/|whatsapp\.com/send/?\?(?:[a-z=&;_]*)phone=)\+?(\d{10,13})", h)
            zap = norm_tel(m.group(1)) if m else ""
            m = re.search(r'href="tel:([+\d]{8,15})"', h)
            tel = norm_tel(m.group(1)) if m else ""
            if not tel:   # dados estruturados da página (schema.org)
                m = re.search(r'"telephone":"([^"]{8,25})"', h)
                tel = norm_tel(m.group(1)) if m else ""
            if not zap and len(tel) == 11:   # celular da imobiliária: quase sempre é o WhatsApp
                zap = tel
        except Exception:
            pass
        _CONTATO_SITES[site] = (zap, tel or zap)
    return _CONTATO_SITES[site]

# WhatsApp público das imobiliárias que a coleta lê no site próprio (conferido em 11/12/2026 no site de cada uma ou no VivaReal)
TEL_IMOBS = {
    "RJC Imobiliária": "21994033825", "Família Bacellar": "21935008333", "Julio Bogoricin": "21992783077",
    "Simões & Fernandes": "21975068193", "Solange Azevedo": "21996230767", "Walker Imobiliária": "21998212008",
    "Adilza Imóveis": "21964122773", "Melhores Imóveis no Rio": "21999059595", "Okre Imóveis": "21991167127",
    "Diluane": "21996650564", "CEMA": "21996673389", "Lopes Enjoy": "2134349000", "Enjoy Imóveis": "2134349000",
    "Miguez": "21996359994", "MaisVeloz": "21968724142", "Paiva Soluções": "21999239300", "Nova Época": "21972627698",
    "Aliança Viva": "21994622528", "Lopes Nova Tijuca": "21966463446", "Lessa Imóveis": "21986584019", "Notini": "21999911038",
    "Kiffer Imóveis": "2132540404", "Accioly Group": "21960185639", "Coluna Imóveis": "21965583136",
    "Marchipp Imóveis": "21971181906", "AST Imóveis": "21971601045", "Movv": "2126133752",
    "Predial Invest": "21970097096", "Self Spin": "21935003663",
    "QuintoAndar": "1150280245",   # o número que o próprio QuintoAndar põe nos anúncios dele no Chaves na Mão
}
_PAL_IMOB = {"imobiliaria", "imobiliarias", "imobiliario", "imobiliarios", "imovel", "imoveis", "ltda", "me", "eireli", "sa", "negocios",
             "de", "da", "do", "e", "assessoria", "administradora", "consultoria", "empreendimentos", "creci"}
def _chave_imob(nome):
    """Nome da imobiliária sem acento e sem as palavras genéricas, para reconhecer a mesma em sites diferentes."""
    n = re.sub(r"\(.*?\)", " ", sem_acento(nome or "").lower())
    return " ".join(w for w in re.findall(r"[a-z0-9]+", n) if w not in _PAL_IMOB)

def preencher_contatos(*listas):
    """Telefone para o anúncio que veio sem: 1) o número escrito no texto; 2) o da mesma imobiliária em outro anúncio
    (VivaReal e Chaves na Mão informam); 3) o do site dela. Só preenche o que está vazio."""
    from collections import Counter
    agenda = {}
    for v in (v for l in listas for v in l):
        n = v.get("zap") or v.get("tel")
        k = n and v.get("fonte") in ("VivaReal", "Chaves na Mão") and _chave_imob(v.get("anunciante"))
        if k: agenda.setdefault(k, Counter())[n] += 2 if v.get("zap") else 1
    melhor = {}
    # telefone fixo só vira botão do WhatsApp se alguém o informou como WhatsApp
    zaps = {v["zap"] for l in listas for v in l if v.get("zap")} | set(TEL_IMOBS.values())
    for k, c in agenda.items():
        n, q = c.most_common(1)[0]
        if q >= 0.6 * sum(c.values()): melhor[k] = n
    melhor.update({_chave_imob(k): n for k, n in TEL_IMOBS.items()})
    falta = Counter()
    for v in (v for l in listas for v in l):
        if v.get("zap") or len(v.get("tel") or "") == 11: continue
        n = (tel_do_texto((v.get("descricao") or "") + " " + (v.get("titulo") or "")) if not v.get("tel") else "") \
            or melhor.get(_chave_imob(v.get("anunciante"))) or (melhor["quintoandar"] if v["fonte"] == "QuintoAndar" else "")
        if n:
            if len(n) == 11 or n in zaps: v["zap"] = n
            v["tel"] = v.get("tel") or n
        elif not v.get("tel"):
            falta[v["fonte"]] += 1
    log("Contatos: sem telefone, antes de juntar repetidos:", dict(falta))

# ---------------- o que o usuário gosta (etiqueta "Sua cara") ----------------
# Uma lista só: a página recebe pronto em "pal" (antes a regra ficava copiada na página e só via o começo da descrição).
PALAVRAS = [   # (rótulo, expressão no texto sem acento)
    ("taco", r"\btacos?\b"),
    ("reformado", r"\b(?:reformad|modernizad|repaginad)[oa]s?\b|\bretrofit"),
    ("janela ampla", r"\bjanel(?:ao|oes)\b|\bjanelas? (?:(?:bem|muito|super) )?(?:ampl|grand|enorm|panoramic|generos|larg)\w*"
                     r"|\b(?:ampl|grand|enorm|generos)\w+ janelas?\b|\bjanelas? (?:do )?(?:chao|piso) ao teto|\bporta[- ]janela|\bportas?[- ]balcao"
                     r"|\b(?:parede|pele) de vidro|\bbay window"),
    ("varanda", r"\bvarand\w*|\bsacad(?:a|as|ao)\b|\bbalcony\b"),
    ("sala de 2 ambientes", r"\b(?:salas?|salao|saloes|living|sl)\b(?: \w+){0,3} (?:2|dois|duplos?|3|tres) (?:ambi?entes?|amb)\b|\b(?:2|dois|3|tres) ambientes\b"
                            r"|\bsal(?:a|ao) (?:(?:bem|muito|super) )?(?:ampl|espacos|grand)\w*|\b(?:ampl|espacos)\w+ (?:sala|salao|living)\b|\bsala duplas?"),
    ("área externa", r"\bgarden\b|\b(?:area|espaco) (?:externa|externo|descobert[ao]|aberta|aberto)\b|\bquintal|\bterraco|\bpatio (?:privativo|interno|proprio)|"
                     r"\bjardim (?:privativ|de inverno|propri|intern)\w*|\bjardineira|\bdeck\b"),
    ("sem elevador", r"\bsem elevador|\bnao (?:tem|possui) elevador|\bescadas?\b(?! (?:de incendio|rolante))"),
    ("pé-direito alto", r"\bpe[- ]direito"),
    ("prédio antigo", r"\boriginal|predio antigo|classico|art deco|anos (?:40|50|60|70)"),
]
PALAVRAS = [(r, re.compile(x)) for r, x in PALAVRAS]
_NAO_TEM = re.compile(r"\b(?:sem|nao (?:tem|possui|ha|conta com))\s+(?:(?:a|o|uma?)\s+)?(?:varand\w*|sacada|quintal|terraco|area externa|janel\w+)")
# reforma que não é do apartamento (portaria, fachada…) ou que ainda falta fazer
_NAO_REFORMA = re.compile(r"\b(?:portarias?|fachadas?|predio|edificio|condominio|elevador(?:es)?|hall|entrada|piscina|academia|playground|salao de festas|areas? comu(?:m|ns))"
                          r"(?: \w+){0,2} (?:reformad|modernizad|repaginad|retrofit)\w*"
                          r"|\b(?:nao|precisa|precisando|necessita|para|pra|a|deve|pode|podendo)(?: de)? (?:foi |esta |e |ser |sendo )?(?:reformad|modernizad|repaginad)\w*")
_JANELA_PEQUENA = re.compile(r"\bjanel(?:a|as|inha|inhas) (?:muito |bem )?pequen(?:in)?[ao]s?\b|\bjanelinhas?\b|\bpequenas? janelas?\b")
# características marcadas no cadastro do anúncio (VivaReal e QuintoAndar), que valem mesmo sem texto
SINAIS = {"BALCONY": "varanda", "GOURMET_BALCONY": "varanda", "BARBECUE_BALCONY": "varanda", "LARGE_WINDOW": "janela ampla",
          "BACKYARD": "área externa", "HIGH_CEILING_HEIGHT": "pé-direito alto", "LARGE_ROOM": "sala de 2 ambientes",
          "VARANDA": "varanda", "VARANDA_GOURMET": "varanda", "QUINTAL": "área externa", "GARDEN_QA": "área externa"}

def sinais_de(lista, qa=False):
    # no VivaReal GARDEN é quase sempre o jardim do condomínio; no QuintoAndar é o apartamento garden
    return sorted({SINAIS[k] for k in ((x + "_QA" if qa and x == "GARDEN" else x) for x in lista or []) if k in SINAIS})

def marcar_palavras(lista):
    """Põe em v["pal"] o que o anúncio tem do gosto do usuário; janela pequena no texto tira o anúncio da etiqueta (v["jp"])."""
    for v in lista:
        txt = re.sub(r"\s+", " ", sem_acento((v.get("titulo") or "") + " . " + (v.get("descricao") or "")).lower())
        v["jp"] = bool(_JANELA_PEQUENA.search(txt))
        txt = _NAO_REFORMA.sub(" ", _NAO_TEM.sub(" ", txt))
        s = set(v.get("sinais") or ())
        v["pal"] = [r for r, x in PALAVRAS if r in s or x.search(txt)]

# ---------------- VivaReal ----------------
VR_URL = "https://glue-api.vivareal.com/v2/listings"
VR_HDR = {"x-domain": ".vivareal.com.br", "Origin": "https://www.vivareal.com.br", "Referer": "https://www.vivareal.com.br/"}
VR_CIDADES = [("Rio de Janeiro", "BR>Rio de Janeiro>NULL>Rio de Janeiro"), ("Niterói", "BR>Rio de Janeiro>NULL>Niteroi")]
VR_CAMPOS = ("search(result(listings(listing(id,title,address,pricingInfos,usableAreas,bedrooms,bathrooms,"
             "parkingSpaces,createdAt,updatedAt,unitTypes,unitSubTypes,whatsappNumber,advertiserContact,amenities),"
             "account(name,phones),medias)),totalCount)")
VR_TAM = 30          # limite de página aceito pela API
VR_FROM_MAX = 990    # a API recusa "from" acima de ~1000

def vr_req(cidade, locid, frm, pmin=None, pmax=TOTAL_MAX, ordenar=False, campos=VR_CAMPOS, tam=VR_TAM):
    q = {"business": "RENTAL", "listingType": "USED", "unitTypes": "APARTMENT,HOME,CONDOMINIUM", "usageTypes": "RESIDENTIAL",
         "addressCity": cidade, "addressState": "Rio de Janeiro", "addressLocationId": locid,
         "addressCountry": "Brasil", "size": str(tam), "from": str(frm), "includeFields": campos,
         "categoryPage": "RESULT", "priceMax": str(pmax)}  # área filtrada aqui (mantém sem metragem)
    if pmin is not None:
        q["priceMin"] = str(pmin)
    if ordenar:
        q["sort"] = "createdAt DESC"
    d = http_json(VR_URL + "?" + urllib.parse.urlencode(q), VR_HDR)
    s = d["search"]
    return s.get("totalCount", 0), (s.get("result") or {}).get("listings", [])

def vr_item(x, neg="RENTAL"):
    L = x["listing"]
    a = L.get("address") or {}
    pt = a.get("point") or {}
    lat, lng = pt.get("lat"), pt.get("lon")
    if not lat and pt.get("approximateLat"):  # anunciante escondeu o endereço exato
        lat, lng = pt["approximateLat"], pt["approximateLon"]
        pt = {**pt, "aproximated": True}
    if not lat:
        return None
    p = next((p for p in L.get("pricingInfos") or [] if p.get("businessType") == neg), None)
    if not p or (p.get("rentalInfo") or {}).get("period") in ("DAILY", "WEEKLY"):
        return None
    if neg == "SALE":
        p = {**p, "price": 0, "_venda": num(p.get("price"))}
    aluguel, condo, iptu = num(p.get("price")), num(p.get("monthlyCondoFee")), num(p.get("yearlyIptu")) / 12
    fotos = [m["url"].replace("{description}", "foto").replace("{action}", "crop")
             .replace("{width}", "640").replace("{height}", "420")
             for m in (x.get("medias") or []) if m.get("type") == "IMAGE" and m.get("url")][:MAX_FOTOS]
    q = (L.get("bedrooms") or [0])[0]
    ut = " ".join((L.get("unitTypes") or []) + (L.get("unitSubTypes") or []))
    tipo = tipo_imovel(ut) if ut else "Apartamento"
    if not tipo:
        return None
    extra = {"neg": "venda", "preco": p["_venda"]} if neg == "SALE" else {}
    return {**extra,
        "id": f"{'vv' if neg == 'SALE' else 'vr'}-{L['id']}", "fonte": "VivaReal", "tipo": tipo,
        "url": f"https://www.vivareal.com.br/imovel/{'casa' if tipo == 'Casa' else 'apartamento'}-{str(q) + '-quartos-' if q else ''}id-{L['id']}/",
        "lat": lat, "lng": lng, "aprox": bool(pt.get("aproximated")),
        "aluguel": aluguel, "condominio": condo, "iptu": round(iptu, 2),
        "total": round(aluguel + condo), "area": num((L.get("usableAreas") or [0])[0]),
        "quartos": int(num(q)), "banheiros": int(num((L.get("bathrooms") or [0])[0])),
        "vagas": int(num((L.get("parkingSpaces") or [0])[0])),
        "bairro": a.get("neighborhood") or "", "cidade": a.get("city") or "",
        "endereco": " ".join(v for v in [a.get("street"), a.get("streetNumber")] if v),
        "fotos": fotos, "titulo": L.get("title") or "", "criado": L.get("createdAt"),
        "video": next((m["url"] for m in (x.get("medias") or []) if m.get("type") in ("VIDEO", "VIDEO_TOUR") and m.get("url")), None),
        "anunciante": (x.get("account") or {}).get("name") or "",
        "sinais": sinais_de(L.get("amenities")),
        "zap": norm_tel(L.get("whatsappNumber")),
        "tel": next((t for t in map(norm_tel, (L.get("advertiserContact") or {}).get("phones") or []) if t), "")
               or norm_tel(L.get("whatsappNumber")),
    }

def vr_faixa(cidade, locid, pmin, pmax, saida):
    """Coleta uma faixa de preço; divide ao meio se passar do limite de paginação."""
    total, _ = vr_req(cidade, locid, 0, pmin, pmax, campos="search(totalCount)", tam=1)
    if total > VR_FROM_MAX + VR_TAM and pmax - pmin > 50:
        meio = (pmin + pmax) // 2
        vr_faixa(cidade, locid, pmin, meio, saida)
        vr_faixa(cidade, locid, meio + 1, pmax, saida)
        return
    frm = 0
    while frm < min(total, VR_FROM_MAX + VR_TAM):
        _, ls = vr_req(cidade, locid, frm, pmin, pmax)
        for x in ls:
            it = vr_item(x)
            if it:
                saida[it["id"]] = it
        if not ls:
            break
        frm += VR_TAM
        time.sleep(random.uniform(0.8, 1.6))

def coletar_vivareal_completo():
    saida = {}
    for cidade, locid in VR_CIDADES:
        antes = len(saida)
        vr_faixa(cidade, locid, 0, TOTAL_MAX, saida)
        log(f"VivaReal completo {cidade}: {len(saida) - antes}")
    return list(saida.values())

def coletar_vivareal_novos(conhecidos):
    """Só os mais recentes: para quando uma página inteira já é conhecida."""
    saida = {}
    for cidade, locid in VR_CIDADES:
        for pag in range(10):
            _, ls = vr_req(cidade, locid, pag * VR_TAM, ordenar=True)
            novos = 0
            for x in ls:
                it = vr_item(x)
                if it:
                    if it["id"] not in conhecidos and passa_filtro(it):
                        novos += 1
                    saida[it["id"]] = it
            if not ls or novos == 0:
                break
            time.sleep(random.uniform(0.8, 1.6))
    log(f"VivaReal incremental: {len(saida)} vistos")
    return list(saida.values())

# ---------------- OLX (melhor esforço) ----------------
# Os dados de cada anúncio vêm no JSON embutido da página (fotos, condomínio, IPTU, área, data).
OLX_BASE = "https://www.olx.com.br/imoveis/aluguel/apartamentos/estado-rj/rio-de-janeiro-e-regiao/"
OLX_BASE_CASAS = "https://www.olx.com.br/imoveis/aluguel/casas/estado-rj/rio-de-janeiro-e-regiao/"
# no OLX o município do Rio fica em ".../centro"; Niterói em ".../niteroi"
OLX_MUNICIPIOS = [("centro", 4, 25), ("niteroi", 2, 11)]   # (caminho, páginas por hora, páginas na varredura diária)
# bairros com endereço próprio no OLX (Zona Sul, Centro, Niterói); a Zona Norte não tem
OLX_BAIRROS = ["zona-sul/copacabana", "zona-sul/botafogo", "zona-sul/flamengo", "zona-sul/laranjeiras",
               "zona-sul/catete", "zona-sul/gloria", "zona-sul/humaita", "zona-sul/lagoa", "zona-sul/jardim-botanico",
               "zona-sul/leme", "zona-sul/ipanema", "zona-sul/leblon", "centro/centro", "centro/santa-teresa",
               "niteroi/centro", "niteroi/inga", "niteroi/icarai"]
# bairros sem endereço próprio: busca por texto dentro do município do Rio
OLX_BUSCAS = ["tijuca", "maracana", "praca da bandeira", "rio comprido", "estacio", "lapa", "catumbi", "fatima"]
OLX_VARREDURA_HORAS = 24
OLX_PAGINAS_BAIRRO = 8

_PUSH = re.compile(r'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)')

def _fecha(s, j, abre, fecha):
    d, k = 0, j
    while k < len(s):
        ch = s[k]
        if ch == '"':
            k += 1
            while k < len(s) and s[k] != '"':
                k += 2 if s[k] == "\\" else 1
        elif ch == abre:
            d += 1
        elif ch == fecha:
            d -= 1
            if d == 0:
                return k
        k += 1
    return -1

def olx_anuncios_da_pagina(html):
    texto = ""
    for m in _PUSH.finditer(html):
        try:
            texto += json.loads(m.group(1))
        except Exception:
            pass
    out, i = [], texto.find('"ads":[')
    while i >= 0:
        j = i + 6
        k = _fecha(texto, j, "[", "]")
        if k < 0:
            break
        try:
            out += [a for a in json.loads(texto[j:k + 1]) if isinstance(a, dict) and a.get("listId")]
        except Exception:
            pass
        i = texto.find('"ads":[', k)
    return out

def _brl(s):
    return num(re.sub(r"[^\d,]", "", s or "").replace(",", ".")) if s else 0.0

def olx_item(a):
    props = {p.get("name"): p.get("value") for p in a.get("properties") or []}
    loc = a.get("locationDetails") or {}
    cidade, bairro = loc.get("municipality") or "", loc.get("neighbourhood") or ""
    aluguel = _brl(a.get("price") or a.get("priceValue"))
    if not aluguel:
        return None
    tipo = tipo_imovel(a.get("category") or props.get("category") or props.get("real_estate_type"))
    if not tipo:
        return None
    condo, iptu = _brl(props.get("condominio")), _brl(props.get("iptu"))
    area = num(re.sub(r"[^\d]", "", props.get("size") or ""))
    fotos = [im.get("originalWebp") or im.get("original") for im in a.get("images") or [] if im.get("original")][:MAX_FOTOS]
    data = a.get("date")
    return {
        "id": f"olx-{a['listId']}", "fonte": "OLX", "tipo": tipo, "url": a.get("url"), "aprox": True,
        "aluguel": aluguel, "condominio": condo, "iptu": iptu, "total": aluguel + condo, "area": area,
        "quartos": int(num(props.get("rooms"))), "banheiros": int(num(props.get("bathrooms"))),
        "vagas": int(num(props.get("garage_spaces"))), "bairro": bairro, "cidade": cidade, "endereco": "",
        "fotos": fotos, "titulo": (a.get("subject") or "")[:140],
        "criado": iso(datetime.fromtimestamp(data, timezone.utc)) if isinstance(data, (int, float)) else None,
        "video": a.get("url") if a.get("videoCount") else None,
    }

def geocodificar(bairro, cidade, cache):
    chave = f"{sem_acento(bairro)}|{sem_acento(cidade)}"
    if chave in cache:
        return cache[chave]
    q = urllib.parse.urlencode({"q": f"{bairro}, {cidade}, RJ, Brasil", "format": "json", "limit": 1, "countrycodes": "br"})
    try:
        r = http_json("https://nominatim.openstreetmap.org/search?" + q,
                      {"User-Agent": "buscador-apartamentos-local/1.0"}, tentativas=1)
        cache[chave] = [float(r[0]["lat"]), float(r[0]["lon"])] if r else None
    except Exception:
        return None  # não grava no cache; tenta de novo na próxima rodada
    time.sleep(1.1)  # política de uso do Nominatim: 1 requisição/segundo
    return cache[chave]

def _jitter(chave, escala=0.0018):
    """Deslocamento fixo por anúncio (não muda a cada hora) para espalhar pinos do mesmo bairro."""
    import hashlib, math
    h = int(hashlib.md5(chave.encode()).hexdigest()[:12], 16)
    ang = (h % 3600) / 3600 * 2 * math.pi
    r = math.sqrt(((h // 3600) % 1000) / 1000) * escala
    return r * math.sin(ang), r * math.cos(ang)

def olx_paginas(varredura):
    """Lista de (rótulo, url, máx. de páginas)."""
    filtro = f"pe={TOTAL_MAX}&sf=1"  # sem "ss": o OLX tiraria os anúncios sem metragem
    out = [(m, f"{OLX_BASE}{m}?{filtro}", deep if varredura else hora) for m, hora, deep in OLX_MUNICIPIOS]
    if varredura:
        out += [(b, f"{OLX_BASE}{b}?{filtro}", OLX_PAGINAS_BAIRRO) for b in OLX_BAIRROS]
        out += [(f"busca:{q}", f"{OLX_BASE}centro?{filtro}&q={urllib.parse.quote(q)}", 4) for q in OLX_BUSCAS]
    # casas: volume bem menor; 1 página por hora, mais na varredura diária
    out += [(f"casas:{m}", f"{OLX_BASE_CASAS}{m}?{filtro}", (deep // 3 or 1) if varredura else 1) for m, hora, deep in OLX_MUNICIPIOS]
    if varredura:
        out += [(f"casas:{b}", f"{OLX_BASE_CASAS}{b}?{filtro}", 3) for b in OLX_BAIRROS]
    return out

OLX_DETALHES_POR_RODADA = 12   # a página do anúncio bloqueia mais rápido que a lista; poucos e devagar

def olx_detalhe(html_txt):
    """Da página do anúncio: centro do mapa (CEP), rua, descrição e fotos."""
    import html as H
    h = H.unescape(html_txt)
    out = {}
    la, lo = re.search(r'"mapLati":(-?[\d.]+)', h), re.search(r'"mapLong":(-?[\d.]+)', h)
    if la and lo:
        out["lat"], out["lng"] = float(la.group(1)), float(lo.group(1))
    m = re.search(r'"address":"([^"]{3,120})","neighbourhood"', h)
    if m:
        out["endereco"] = m.group(1)
    for bloco in re.findall(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', html_txt, re.S):
        try:
            j = json.loads(bloco)
        except Exception:
            continue
        for o in (j if isinstance(j, list) else [j]):
            if isinstance(o, dict) and o.get("description") and o.get("image"):
                out["descricao"] = re.sub(r"<br\s*/?>", "\n", o["description"]).strip()
                ims = o["image"] if isinstance(o["image"], list) else [o["image"]]
                out["fotos"] = [i.get("contentUrl") if isinstance(i, dict) else i for i in ims if i][:MAX_FOTOS]
    return out

class _Estourou(Exception): pass

from contextlib import contextmanager
@contextmanager
def _prazo(seg, nome):
    """Último recurso contra navegador travado: interrompe o bloco depois de seg segundos (só no Linux, onde roda a
    coleta). Em 20/12/2026 a OLX travou 86 min sem dar erro e o GitHub cancelou a rodada inteira, sem publicar."""
    import signal
    if not hasattr(signal, "SIGALRM"):
        yield; return
    def estourou(*_):
        signal.alarm(90)   # se o fechamento do navegador também travar, interrompe de novo
        raise _Estourou(f"{nome}: passou de {seg // 60} min, interrompido")
    antes = signal.signal(signal.SIGALRM, estourou)
    signal.alarm(seg)
    try:
        yield
    finally:
        signal.alarm(0); signal.signal(signal.SIGALRM, antes)

OLX_TEMPO = 20 * 60   # a OLX para sozinha depois disso e devolve o que leu (na última rodada boa levou 17 min)

def coletar_olx(varredura=False, detalhados=frozenset()):
    try:
        import os
        # navegador dentro da pasta do projeto (o AppData do app do Claude é virtualizado)
        os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(BASE / ".navegadores"))
        from playwright.sync_api import sync_playwright
    except ImportError:
        log("OLX: Playwright não instalado; pulando")
        return None, False
    brutos, bloqueado, paginas = {}, False, 0
    t0 = time.time()
    with sync_playwright() as p:
        try:
            b = p.chromium.launch(headless=True, channel="chromium")
        except Exception:
            b = p.chromium.launch(headless=True)
        pg = b.new_context(locale="pt-BR", viewport={"width": 1366, "height": 900}, user_agent=UA).new_page()
        pg.set_default_timeout(45000)
        for rotulo, base, maxp in olx_paginas(varredura):
            if time.time() - t0 > OLX_TEMPO:
                log(f"OLX: passou de {OLX_TEMPO // 60} min; fico com o que já li"); break
            for n in range(1, maxp + 1):
                url = base + (f"&o={n}" if n > 1 else "")
                try:
                    r = pg.goto(url, wait_until="domcontentloaded", timeout=45000)
                    pg.wait_for_timeout(2500)
                except Exception as e:
                    log("OLX: erro ao abrir", url, repr(e)[:100])
                    break
                if (r and r.status >= 400) or "Attention Required" in pg.title() or "Just a moment" in pg.title():
                    log(f"OLX: bloqueado pelo site (HTTP {r.status if r else '?'}) após {paginas} páginas")
                    bloqueado = True
                    break
                paginas += 1
                ads = olx_anuncios_da_pagina(pg.content())
                novos = sum(1 for a in ads if a["listId"] not in brutos)
                for a in ads:
                    brutos[a["listId"]] = a
                if len(ads) < 30 or (n > 1 and novos == 0):  # última página ou repetiu
                    break
                time.sleep(random.uniform(1.5, 3.0))
            if bloqueado:
                break
        # anúncios ainda sem detalhe: abre a página de cada um (poucos por rodada)
        detalhes = {}
        if not bloqueado:
            fila = [a for a in brutos.values() if f"olx-{a['listId']}" not in detalhados
                    and sem_acento((a.get("locationDetails") or {}).get("municipality")) in CIDADES_OK]
            for a in fila[:OLX_DETALHES_POR_RODADA]:
                if time.time() - t0 > OLX_TEMPO:
                    break
                try:
                    r = pg.goto(a["url"], wait_until="domcontentloaded", timeout=45000)
                    pg.wait_for_timeout(1500)
                except Exception:
                    continue
                if (r and r.status >= 400) or "Attention Required" in pg.title() or "Just a moment" in pg.title():
                    log("OLX: bloqueado ao abrir anúncios; detalhes param aqui")
                    break
                d = olx_detalhe(pg.content())
                if d:
                    detalhes[f"olx-{a['listId']}"] = d
                time.sleep(random.uniform(6.0, 12.0))
            log(f"OLX: detalhes lidos de {len(detalhes)} anúncios (faltavam {len(fila)})")
        b.close()
    if not brutos:
        return None, bloqueado
    cache = carregar(GEOCACHE, {})
    itens = []
    for a in brutos.values():
        it = olx_item(a)
        if not it or not it["bairro"] or sem_acento(it["cidade"]) not in CIDADES_OK:
            continue
        g = geocodificar(it["bairro"], it["cidade"], cache)
        if not g:
            continue
        dy, dx = _jitter(it["id"])
        it["lat"], it["lng"] = g[0] + dy, g[1] + dx
        d = detalhes.get(it["id"])
        if d:
            it.update({k: v for k, v in d.items() if v})
            it["det"] = True
        itens.append(it)
    salvar(GEOCACHE, cache)
    log(f"OLX{' (varredura)' if varredura else ''}: {paginas} páginas, {len(brutos)} anúncios, {len(itens)} no Rio/Niterói com local")
    return itens, bloqueado

# ---------------- bairros do perímetro (para fontes que buscam por bairro) ----------------
# ESCOPO_BAIRROS: os bairros escolhidos pelo Amsa (17/12/2026). Entram INTEIROS, pelo nome do bairro do anúncio,
# mesmo fora das áreas desenhadas (vários sites informam o bairro com mais precisão do que a coordenada).
# As áreas desenhadas no mapa continuam somando: o que cai dentro delas também entra.
ESCOPO_BAIRROS = {
    "rio-de-janeiro": ["tijuca", "praca-da-bandeira", "maracana", "grajau", "vila-isabel", "andarai", "fatima",
                       "santa-teresa", "catete", "gloria", "flamengo", "laranjeiras", "botafogo", "copacabana"],
    "niteroi": ["santa-rosa", "fonseca", "sao-domingos", "inga", "centro", "icarai", "sao-francisco", "boa-viagem", "gragoata"],
}
_ALIAS_BAIRRO = {"bairro de fatima": "fatima", "bota fogo": "botafogo"}
def _bkey(b):
    k = re.sub(r"[^a-z0-9 ]+", " ", sem_acento(b)).strip()
    k = re.sub(r"\s+", " ", k)
    return _ALIAS_BAIRRO.get(k, k)
ESCOPO_SET = {cid: {_bkey(b.replace("-", " ")) for b in l} for cid, l in ESCOPO_BAIRROS.items()}
BAIRROS_BUSCA = {k: list(v) for k, v in ESCOPO_BAIRROS.items()}
CIDADE_NOME = {"rio-de-janeiro": "Rio de Janeiro", "niteroi": "Niterói"}
BAIRROS_BUSCA_FIXOS = {k: list(v) for k, v in BAIRROS_BUSCA.items()}

def _flight(html):
    out = []
    for m in _PUSH.finditer(html):
        try:
            out.append(json.loads(m.group(1)))
        except Exception:
            pass
    return "".join(out)

def _objeto(txt, ini):
    """Objeto JSON que começa em txt[ini] == '{'."""
    k = _fecha(txt, ini, "{", "}")
    return json.loads(txt[ini:k + 1]) if k > 0 else None

# ---------------- Chaves na Mão (agrega muitas imobiliárias pequenas) ----------------
CNM_BASE = "https://www.chavesnamao.com.br/apartamentos-para-alugar/"
CNM_TIPOS = {"Apartamento": "https://www.chavesnamao.com.br/apartamentos-para-alugar/",
             "Casa": "https://www.chavesnamao.com.br/casas-para-alugar/"}
CNM_IMG = "https://www.chavesnamao.com.br/imn/0640X0480/N/80/imoveis/"

class SiteRecusou(Exception):
    """O site respondeu com bloqueio (CAPTCHA, 403, 429...): a leitura para na hora, sem insistir nem contornar."""

def _get_html(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "pt-BR,pt;q=0.9"})
    with urllib.request.urlopen(req, timeout=40) as r:
        return r.read().decode("utf8", "replace")

def cnm_pagina(url, transacoes=("RENT", "rent")):
    t = _flight(_get_html(url))
    total = re.search(r'"totalResults":(\d+)', t)
    total = int(total.group(1)) if total else 0
    # imagem e coordenada vêm na lista de pontos do mapa
    pontos = {}
    for m in re.finditer(r'\{"id":(\d+),"lat":', t):
        o = _objeto(t, m.start())
        if o:
            pontos[o["id"]] = o
    # as fotos de cada anúncio ficam num objeto "pictures" separado; o caminho traz o id do anúncio
    fotos = {}
    for m in re.finditer(r'"pictures":\{', t):
        try:
            o = _objeto(t, m.start() + len('"pictures":'))
        except Exception:
            o = None
        lst = _cnm_todas((o or {}).get("list") or [], (o or {}).get("count"))
        if lst:
            partes = lst[0].split("/")
            if len(partes) > 1 and partes[1].isdigit():
                fotos[int(partes[1])] = [CNM_IMG + f for f in lst]
    anuncios, vistos = [], set()
    for m in re.finditer(r'"prices":\{"main"', t):
        ini = _inicio_objeto(t, m.start())   # objeto do anúncio que contém "prices"
        o = _objeto(t, ini) if ini is not None else None
        if o and o.get("id") not in vistos and o.get("transaction") in transacoes and o.get("location"):
            vistos.add(o.get("id"))
            if isinstance(o.get("pictures"), dict) and o["pictures"].get("list"):
                o["_fotos"] = [CNM_IMG + f for f in _cnm_todas(o["pictures"]["list"], o["pictures"].get("count"))]
            elif o.get("id") in fotos:
                o["_fotos"] = fotos[o["id"]]
            d = o.get("descriptionRaw") or o.get("description")
            o["_descricao"] = _texto_ref(t, d) if isinstance(d, str) else ""
            anuncios.append(o)
    return total, anuncios, pontos

def _cnm_todas(lst, total):
    """A busca traz só as 5 primeiras fotos, mas os nomes seguem -1.jpg, -2.jpg, ... até o total informado."""
    if lst and total and total > len(lst):
        m = re.match(r"(.*-)(\d+)(\.\w+)$", lst[-1])
        if m and int(m.group(2)) == len(lst):
            lst = lst + [f"{m.group(1)}{k}{m.group(3)}" for k in range(len(lst) + 1, min(total, MAX_FOTOS) + 1)]
    return lst

def _texto_ref(t, d):
    """Textos longos do Next.js vêm como referência "$105" para uma linha "105:T<tam>,<texto>"."""
    if not d.startswith("$"):
        return d
    m = re.search(r"(?<![0-9a-zA-Z])" + re.escape(d[1:]) + r":T([0-9a-f]+),", t)
    if not m:
        return ""
    bruto = t[m.end():m.end() + int(m.group(1), 16)]
    return bruto.encode("utf-8")[:int(m.group(1), 16)].decode("utf-8", "ignore")

def _inicio_objeto(txt, i):
    """Posição do '{' do objeto que contém a posição i (ignora chaves dentro de strings de forma simples)."""
    d, k = 0, i
    while k > 0:
        c = txt[k]
        if c == "}":
            d += 1
        elif c == "{":
            if d == 0:
                return k
            d -= 1
        k -= 1
    return None

def _cnt(x):
    return num(x.get("count")) if isinstance(x, dict) else num(x) if isinstance(x, (int, float, str)) and not str(x).startswith("$") else 0

def _d(x):
    return x if isinstance(x, dict) else {}

def cnm_tel(o):
    """(WhatsApp, telefone) que o anunciante publica no Chaves na Mão."""
    f = _d(_d(o.get("publisher")).get("phones"))
    if not f.get("public"): return "", ""
    zaps = f.get("whatsapp") if isinstance(f.get("whatsapp"), list) else []
    zap = next((t for t in map(norm_tel, zaps) if t), "")
    tel = next((t for t in (norm_tel(_d(f.get(k)).get("number")) for k in ("cellphone", "commercial", "landline")) if t), "")
    return zap, tel or zap

def cnm_item(o, ponto, cidade):
    pr = _d(o.get("prices"))
    aluguel = num(pr.get("rawPrice")) or _brl(pr.get("main"))
    if not aluguel:
        return None
    loc = _d(o.get("location"))
    geo = _d(loc.get("geoposition"))
    publico = loc.get("publicAddress") and geo.get("lat")
    if not publico:
        geo = _d(_d(loc.get("neighborhood")).get("geoposition"))
    lat = num(geo.get("lat")) or (ponto or {}).get("lat")
    lng = num(geo.get("lon")) or (ponto or {}).get("lon")
    prev = _d(_d(ponto).get("listingPreview"))
    foto = prev.get("image")
    return {
        "id": f"cnm-{o['id']}", "fonte": "Chaves na Mão", "tipo": tipo_imovel(_d(o.get("realtyType")).get("name") or prev.get("realtyType")) or "Apartamento", "url": "https://www.chavesnamao.com.br" + (o.get("url") or ""),
        "lat": lat or None, "lng": lng or None, "aprox": not publico,
        "aluguel": aluguel, "condominio": _brl(pr.get("condominiumFee")), "iptu": _brl(pr.get("iptuValue")),
        "total": aluguel + _brl(pr.get("condominiumFee")),
        "area": num(_d(o.get("area")).get("useful") or _d(o.get("area")).get("total") or prev.get("area")),
        "quartos": int(_cnt(o.get("bedrooms")) or num(prev.get("bedrooms"))), "banheiros": int(_cnt(o.get("bathrooms")) or num(prev.get("bathrooms"))),
        "vagas": int(_cnt(o.get("garages")) or num(prev.get("garages"))),
        "bairro": _d(loc.get("neighborhood")).get("name") or "", "cidade": _d(loc.get("city")).get("name") or cidade,
        "endereco": (_d(loc.get("street")).get("name") or "") if publico else "",
        "fotos": (o.get("_fotos") or ([CNM_IMG + foto] if foto else []))[:MAX_FOTOS], "titulo": (o.get("title") or "")[:140],
        "descricao": (o.get("_descricao") or "").strip(),
        "anunciante": (_d(o.get("publisher")).get("name") or "").strip(),
        "zap": cnm_tel(o)[0], "tel": cnm_tel(o)[1],
        "video": _d(o.get("media")).get("videoUrl") or None,
    }

def coletar_chavesnamao():
    itens, paginas = {}, 0
    for cid, bairros in BAIRROS_BUSCA.items():
        for b in bairros:
          for base_tipo in CNM_TIPOS.values():
            base = f"{base_tipo}rj-{cid}/{b}/"
            pg, total = 1, None
            while True:
                url = base + (f"?pg={pg}" if pg > 1 else "")
                try:
                    total, anuncios, pontos = cnm_pagina(url)
                except Exception as e:
                    log("Chaves na Mão: erro em", url, repr(e)[:100])
                    break
                paginas += 1
                for o in anuncios:
                    it = cnm_item(o, pontos.get(o["id"]), CIDADE_NOME[cid])
                    if it:
                        itens[it["id"]] = it
                if not anuncios or pg * 30 >= total or pg >= 40:
                    break
                pg += 1
                time.sleep(random.uniform(0.8, 1.5))
            time.sleep(random.uniform(0.5, 1.0))
    log(f"Chaves na Mão: {paginas} páginas, {len(itens)} anúncios")
    return list(itens.values())

# ---------------- Imovelweb (melhor esforço; bloqueia robôs às vezes) ----------------
IW_BASE = "https://www.imovelweb.com.br/apartamentos-aluguel-"
IW_TIPOS = {"Apartamento": "https://www.imovelweb.com.br/apartamentos-aluguel-", "Casa": "https://www.imovelweb.com.br/casas-aluguel-"}
JS_IW = r"""
() => [...document.querySelectorAll('[data-qa="posting PROPERTY"]')].map(c => {
  const q = s => { const e = c.querySelector(`[data-qa="${s}"]`); return e ? e.innerText : ''; };
  const fotos = [...c.querySelectorAll('img')].map(i => i.getAttribute('src') || i.getAttribute('data-flickity-lazyload') || '')
     .filter(u => u.includes('imovelwebcdn.com/avisos'));
  const end = c.querySelector('[class*="location-address"]');
  return {id: c.dataset.id, url: (c.dataset.toPosting || '').split('?')[0], preco: q('POSTING_CARD_PRICE'),
          feat: q('POSTING_CARD_FEATURES'), local: q('POSTING_CARD_LOCATION'), endereco: end ? end.innerText : '',
          anunciante: (c.querySelector('[data-qa="POSTING_CARD_PUBLISHER"] img') || {}).alt || '', fotos: [...new Set(fotos)]};
})
"""

def iw_item(c, cidade):
    precos = re.findall(r"R\$\s*([\d\.]+)", c.get("preco") or "")
    if not precos:
        return None
    aluguel = _brl(precos[0])
    mc = (re.search(r"R\$\s*([\d\.]+)\s*Condom", c.get("preco") or "", re.I)
          or re.search(r"Cond\w*\.?\s*:?\s*R\$\s*([\d\.]+)", c.get("preco") or "", re.I))
    feat = c.get("feat") or ""
    ma = re.search(r"(\d+)\s*m²\s*(?:útil|tot)", feat) or re.search(r"(\d+)\s*m²", feat)
    mq = re.search(r"(\d+)\s*qu", feat)
    mb = re.search(r"(\d+)\s*ban", feat)
    mv = re.search(r"(\d+)\s*vaga", feat)
    local = [p.strip() for p in (c.get("local") or "").split(",")]
    bairro = local[0] if local else ""
    fotos = [f.replace("/360x266/", "/720x532/") for f in c.get("fotos") or []][:MAX_FOTOS]
    return {
        "id": f"iw-{c['id']}", "fonte": "Imovelweb", "tipo": c.get("_tipo") or "Apartamento", "url": "https://www.imovelweb.com.br" + c["url"], "aprox": True,
        "aluguel": aluguel, "condominio": _brl(mc.group(1)) if mc else 0.0, "iptu": 0.0,
        "total": aluguel + (_brl(mc.group(1)) if mc else 0.0), "area": num(ma.group(1)) if ma else 0.0,
        "quartos": int(mq.group(1)) if mq else 0, "banheiros": int(mb.group(1)) if mb else 0,
        "vagas": int(mv.group(1)) if mv else 0, "bairro": bairro, "cidade": cidade,
        "endereco": (c.get("endereco") or "").strip(), "fotos": fotos, "titulo": "",
        "anunciante": c.get("anunciante") or "",
    }

def coletar_imovelweb():
    try:
        import os
        os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(BASE / ".navegadores"))
        from playwright.sync_api import sync_playwright
    except ImportError:
        return None, False
    brutos, bloqueado, paginas = [], False, 0
    with sync_playwright() as p:
        try:
            b = p.chromium.launch(headless=True, channel="chromium")
        except Exception:
            b = p.chromium.launch(headless=True)
        pg = b.new_context(locale="pt-BR", viewport={"width": 1366, "height": 900}, user_agent=UA).new_page()
        for cid, bairros in BAIRROS_BUSCA.items():
            for bai in bairros:
              for tipo_iw, base_iw in IW_TIPOS.items():
                if bloqueado:
                    break
                for n in range(1, 11):
                    url = f"{base_iw}{bai}-{cid}" + (f"-pagina-{n}" if n > 1 else "") + ".html"
                    try:
                        r = pg.goto(url, wait_until="domcontentloaded", timeout=45000)
                        pg.wait_for_timeout(2500)
                    except Exception as e:
                        log("Imovelweb: erro ao abrir", url, repr(e)[:80]); break
                    if (r and r.status == 403) or "Just a moment" in pg.title() or "Attention" in pg.title():
                        log(f"Imovelweb: bloqueado após {paginas} páginas"); bloqueado = True; break
                    if r and r.status >= 400:
                        break
                    paginas += 1
                    cards = pg.evaluate(JS_IW)
                    for c in cards:
                        c["_cidade"] = CIDADE_NOME[cid]
                        c["_tipo"] = tipo_iw
                    brutos += cards
                    if len(cards) < 20:
                        break
                    time.sleep(random.uniform(1.5, 3.0))
                if bloqueado:
                    break
            if bloqueado:
                break
        b.close()
    if not brutos:
        return None, bloqueado
    cache = carregar(GEOCACHE, {})
    itens = {}
    for c in brutos:
        it = iw_item(c, c["_cidade"])
        if not it:
            continue
        g = geocodificar(it["bairro"], it["cidade"], cache) if it["bairro"] else None
        if g:
            dy, dx = _jitter(it["id"])
            it["lat"], it["lng"] = g[0] + dy, g[1] + dx
        else:
            it["lat"] = it["lng"] = None
        itens[it["id"]] = it
    salvar(GEOCACHE, cache)
    log(f"Imovelweb: {paginas} páginas, {len(itens)} anúncios")
    return list(itens.values()), bloqueado

# ---------------- Imobiliárias de Niterói com site próprio (plataforma Kenlo) ----------------
# Um mesmo leitor serve para todas as imobiliárias que usam o Kenlo.
KENLO_SITES = {
    "Kiffer Imóveis": "https://www.kifferimoveis.com.br",
    "Accioly Group": "https://www.acciolygroup.com.br",
    "Coluna Imóveis": "https://www.colunaimoveis.com.br",
    "Marchipp Imóveis": "https://www.marchippimoveis.com.br",
    "AST Imóveis": "https://www.astimoveis.com.br",
    "Movv": "https://www.movv.imb.br",
    "Predial Invest": "https://www.predialinvest.com.br",
    # 16/12/2026: anunciam muito no Ingá e em São Domingos (levantamento nos portais); mesma plataforma Kenlo
    "Amim Imóveis": "https://www.amimimoveis.com.br",
    "LH Costa Imóveis": "https://www.lhcostaimoveis.com.br",
    "Seg Imóveis": "https://www.segimoveis.com.br",
    "União Imóveis Niterói": "https://www.uniaoimoveisniteroi.com.br",
}
KENLO_HORAS = 6

def kenlo_pagina(html):
    out, vistos = [], set()
    for idx in ('"index":"prd_sites_listings_v2"', '"index":"prd_sites_listings_new"'):
        for o in _kenlo_indice(html, idx):
            ref = o.get("property_full_reference") or o.get("url")
            if ref not in vistos:
                vistos.add(ref); out.append(o)
    return out

def _kenlo_indice(html, idx):
    out, i = [], html.find(idx)
    while i >= 0:
        ini = _inicio_objeto(html, i)
        fim = _fecha(html, ini, "{", "}") if ini is not None else -1
        if fim > 0:
            try:
                out.append(json.loads(html[ini:fim + 1]))
            except Exception:
                pass
        i = html.find(idx, max(i + 1, fim))
    return out

def _faixa(v):
    return num(v[0]) if isinstance(v, list) and v else num(v)

def kenlo_item(o, imob, site):
    # o índice "new" traz alguns textos como lista de um item só
    o = {k: (v[0] if isinstance(v, list) and v and isinstance(v[0], str) else v) for k, v in o.items()}
    aluguel = _faixa(o.get("rent_price"))
    tipo = tipo_imovel(o.get("property_type") or "")
    if not aluguel or not tipo:
        return None
    iptu = num(o.get("property_tax"))
    if o.get("property_tax_payment") == "YEARLY":
        iptu /= 12
    fotos = [p.get("picture_full") or p.get("picture_thumb") for p in o.get("photos") or [] if p.get("picture_full") or p.get("picture_thumb")]
    ref = o.get("property_full_reference") or o.get("url")
    # o "total_rent" do Kenlo = aluguel + condomínio + IPTU mensal
    condo = num(o.get("condo_fees")) or max(0.0, round(num(o.get("total_rent")) - aluguel - iptu, 2))
    rua = (o.get("full_address") or "").split(" - ")[0].strip()
    return {
        "id": f"imob-{sem_acento(imob).replace(' ', '')}-{ref}", "fonte": "Imobiliárias", "tipo": tipo, "anunciante": imob,
        "url": site + (o.get("url") or ""), "aprox": True,
        "aluguel": aluguel, "condominio": condo, "iptu": round(iptu),
        "total": aluguel + condo, "area": _faixa(o.get("area")),
        "quartos": int(_faixa(o.get("bedrooms"))), "banheiros": int(_faixa(o.get("bathrooms"))),
        "vagas": int(_faixa(o.get("garages"))), "bairro": o.get("neighborhood_display") or o.get("neighborhood") or "",
        "cidade": o.get("city") or "", "endereco": rua, "fotos": fotos[:MAX_FOTOS],
        "titulo": (o.get("heading1") or o.get("website_title") or "")[:140],
        "descricao": (o.get("listing_description") or "").replace("**", "").strip(),
        "video": (o.get("video_url") or "").strip() or None,
    }

def coletar_imobiliarias():
    cache = carregar(GEOCACHE, {})
    itens, paginas, falhas = {}, 0, []
    for imob, site in KENLO_SITES.items():
        antes, pular = len(itens), set()
        for n, cat in [(n, cat) for cat in ("apartamento", "casa") for n in range(1, 41)]:
            if cat in pular:
                continue
            url = f"{site}/imoveis/para-alugar/{cat}/niteroi" + (f"?pagina={n}" if n > 1 else "")
            try:
                objs = kenlo_pagina(_get_html(url))
            except urllib.error.HTTPError as e:
                if e.code == 404:   # acabaram as páginas (ou a imobiliária não tem essa categoria)
                    pular.add(cat); continue
                falhas.append(imob); log(f"Imobiliárias: {imob} falhou em {url}: HTTP {e.code}")
                pular.add(cat); continue
            except Exception as e:
                falhas.append(imob); log(f"Imobiliárias: {imob} falhou em {url}: {repr(e)[:80]}")
                pular.add(cat); continue
            paginas += 1
            novos = 0
            for o in objs:
                it = kenlo_item(o, imob, site)
                if it:
                    it["zap"], it["tel"] = contato_do_site(site)
                if it and it["id"] not in itens:
                    novos += 1
                    itens[it["id"]] = it
            if len(objs) < 12 or novos == 0:
                pular.add(cat); continue
            time.sleep(random.uniform(0.6, 1.2))
        log(f"Imobiliárias: {imob}: {len(itens) - antes} apartamentos para alugar em Niterói")
    for it in itens.values():
        g = geocodificar(it["bairro"], it["cidade"], cache) if it["bairro"] else None
        if g:
            dy, dx = _jitter(it["id"])
            it["lat"], it["lng"] = g[0] + dy, g[1] + dx
        else:
            it["lat"] = it["lng"] = None
    salvar(GEOCACHE, cache)
    log(f"Imobiliárias: {paginas} páginas, {len(itens)} anúncios")
    return list(itens.values()), falhas

# ---------------- Lopes (rede nacional: reúne as franquias, inclusive Lopes Niterói, Nova Tijuca e Enjoy) ----------------
# A página de busca (/busca/venda/br/rj/niteroi/inga) traz os anúncios nos dados do Angular (ng-state): preço,
# condomínio, rua, coordenada, área, quartos, fotos e descrição. O robots.txt só fecha /campanhas e /associado.
# Cada busca mostra no máximo 20 páginas de 23 (460): quando passa disso, divide por tipo e, se precisar, por quartos.
LOPES = "https://www.lopes.com.br"
LOPES_TIPOS = ("apartamento", "cobertura", "duplex", "studio", "loft", "kitnet", "flat", "casa", "casa-de-vila", "sobrado")
LOPES_TETO = 20 * 23

def _lopes_busca(url):
    try:
        h = _get_html(url)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403, 429):
            raise SiteRecusou(f"HTTP {e.code}")
        if e.code == 404:
            return {"content": [], "totalElements": 0, "totalPages": 0}
        raise
    m = re.search(r'<script id="ng-state" type="application/json">(.*?)</script>', h, re.S)
    if not m:
        return None
    for v in json.loads(m.group(1)).values():
        if isinstance(v, dict) and isinstance(v.get("b"), dict) and isinstance(v["b"].get("products"), dict):
            return v["b"]["products"]
    return {"content": [], "totalElements": 0, "totalPages": 0}

def lopes_rede_item(o, neg):
    sub = (o.get("subPrice") or "").replace("&nbsp;", " ")
    if neg == "venda":
        preco = _brl(o.get("sellingPriceFormat") or o.get("priceFormat"))
    else:   # no aluguel, "priceFormat" é o total do mês; o aluguel vem em "Aluguel: R$ 3.300  Condomínio: …"
        m = re.search(r"Aluguel\D*([\d.,]+)", sub)
        preco = _brl(m.group(1)) if m else 0.0
    tipo = tipo_imovel(o.get("divisionUnitType") or o.get("type"))
    if not preco or not tipo or not o.get("id"):
        return None
    at = {a.get("type"): a.get("value") for a in o.get("attributes") or []}
    cond = re.search(r"Condom[ií]nio\D*([\d.,]+)", sub)
    iptu = re.search(r"IPTU\D*([\d.,]+)", sub)
    loc = o.get("locationDTO") or {}
    rua = (o.get("street") or "").strip() + (f" {loc['number']}" if loc.get("number") and (o.get("street") or "").strip() else "")
    venda = neg == "venda"
    quem = ((o.get("company") or {}).get("short_name") or "Lopes").strip()
    slug = "-".join(filter(None, [("venda" if venda else "aluguel"), re.sub(r"[^a-z0-9]+", "-", sem_acento(tipo).lower())]))
    it = _item_rio(quem, o["id"], f"{LOPES}/imovel/{o['id']}/{slug}", venda, preco, tipo=tipo,
                   bairro=loc.get("neighborhood") or (o.get("neighborhood") or "").split(",")[0].strip(),
                   cidade=loc.get("city") or "", endereco=rua,
                   condominio=_brl(cond.group(1)) if cond else 0.0, iptu=round(_brl(iptu.group(1))) if iptu else 0,
                   area=num(re.sub(r"[^\d,.]", "", at.get("area_attr") or "").replace(".", "").replace(",", ".")),
                   quartos=int(num(at.get("bedroom_attr"))), banheiros=int(num(at.get("bathroom_attr"))),
                   vagas=int(num(at.get("parking_lots_attr"))),
                   fotos=[f.get("largeUrl") or f.get("mediumUrl") for f in o.get("photo") or [] if f.get("largeUrl") or f.get("mediumUrl")][:MAX_FOTOS],
                   titulo=f"{tipo} em {loc.get('neighborhood') or ''}".strip()[:140], descricao=(o.get("description") or "").strip()[:4000])
    it["id"] = ("lopesv-" if venda else "lopes-") + o["id"]
    if o.get("lat") is not None and o.get("lng") is not None:
        it["lat"], it["lng"], it["aprox"] = float(o["lat"]), float(o["lng"]), False
    return it

def coletar_lopes(neg, bairros=None, pausa=(1.2, 2.2), max_paginas=220):
    """neg: "venda" ou "aluguel". bairros: {cidade: [bairro, ...]} (padrão: BAIRROS_BUSCA, os do perímetro).
    Para em max_paginas por chamada (o resto fica para a próxima)."""
    caminho = "venda" if neg == "venda" else "aluguel"
    itens, paginas, recusou = {}, 0, False
    class _Chega(Exception): pass
    def ler(base, P=None):
        nonlocal paginas
        if P is None:
            if paginas >= max_paginas: raise _Chega()
            P = _lopes_busca(base); paginas += 1
        if not P: return 0
        total, n = P.get("totalElements") or 0, max(1, P.get("totalPages") or 1)
        lista = list(P.get("content") or [])
        for pg in range(2, min(n, 20) + 1):
            time.sleep(random.uniform(*pausa))
            Q = _lopes_busca(f"{base.split('?')[0]}/pagina/{pg}" + ("?" + base.split("?")[1] if "?" in base else "")); paginas += 1
            if not Q or not Q.get("content"): break
            lista += Q["content"]
        for o in lista:
            it = lopes_rede_item(o, neg)
            if it and (neg != "venda" or it["preco"] <= VENDA_MAX):
                itens[it["id"]] = it
        return total
    try:
        alvo = sorted((bairros or BAIRROS_BUSCA).items())
        if neg != "venda":
            # aluguel: a cidade inteira costuma caber nas 20 páginas (dez/2026: Rio 157, Niterói 140 anúncios);
            # ler por cidade gasta ~7 páginas em vez de uma por bairro. O perímetro é aplicado depois, na geração do site.
            resto = []
            for cid, lista in alvo:
                base = f"{LOPES}/busca/{caminho}/br/rj/{cid}"
                P = _lopes_busca(base); paginas += 1
                if P and (P.get("totalElements") or 0) <= LOPES_TETO:
                    if P.get("totalElements"):
                        ler(base, P)
                else:
                    resto.append((cid, lista))
                time.sleep(random.uniform(*pausa))
            alvo = resto
        for cid, lista in alvo:
            for b in lista:
                if paginas >= max_paginas: raise _Chega()
                base = f"{LOPES}/busca/{caminho}/br/rj/{cid}/{b}"
                P = _lopes_busca(base); paginas += 1
                if not P or not P.get("totalElements"):
                    continue
                if P["totalElements"] <= LOPES_TETO:
                    ler(base, P); continue
                for tp in LOPES_TIPOS:   # grande demais: por tipo; e por quartos se ainda passar do teto
                    time.sleep(random.uniform(*pausa))
                    bt = f"{base}/tipo/{tp}"
                    Pt = _lopes_busca(bt); paginas += 1
                    if not Pt or not Pt.get("totalElements"):
                        continue
                    if Pt["totalElements"] <= LOPES_TETO:
                        ler(bt, Pt)
                    else:
                        for q in (1, 2, 3, 4):
                            time.sleep(random.uniform(*pausa)); ler(f"{bt}?quartos={q}")
                time.sleep(random.uniform(*pausa))
    except _Chega:
        log(f"Lopes {neg}: parei em {paginas} páginas (o resto fica para a próxima rodada)")
    except SiteRecusou as e:
        recusou = True; log(f"Lopes {neg}: o site recusou a leitura ({e}); parei por aqui, sem insistir")
    log(f"Lopes {neg}: {paginas} páginas, {len(itens)} anúncios" + (" (leitura interrompida)" if recusou else ""))
    if recusou:
        raise SiteRecusou("Lopes")
    return list(itens.values())

# ---------------- Self Spin (maior imobiliária de Niterói; site na plataforma Arbo) ----------------
# A busca da cidade traz todos os pontos (código, aluguel, coordenada); o detalhe de cada imóvel
# vem da página dele. Só abrimos o detalhe de quem está no perímetro e na faixa de valor.
SELFSPIN = "https://www.selfspin.com.br"

def _next_data(url):
    h = _get_html(url)
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', h, re.S)
    return json.loads(m.group(1))["props"]["pageProps"] if m else {}

def selfspin_item(v):
    aluguel = num(v.get("imv_preco_locacao"))
    tipo = tipo_imovel((v.get("tipo_imovel") or {}).get("timv_nome") or "")
    if not aluguel or not tipo:
        return None
    loc = v.get("imv_location") or {}
    fotos = [f.get("imvft_url") for f in v.get("fotos") or [] if f.get("imvft_url")]
    oculto = bool(v.get("imv_hide_address_wl"))
    return {
        "id": f"imob-selfspin-{v.get('imv_cod_gaia')}", "fonte": "Imobiliárias", "tipo": tipo, "anunciante": "Self Spin", "zap": contato_do_site(SELFSPIN)[0], "tel": contato_do_site(SELFSPIN)[1],
        "url": v.get("url_amiga") or f"{SELFSPIN}/imovel/apartamento/locacao/niteroi/rj/x/{v.get('imv_cod_gaia')}",
        "lat": loc.get("lat"), "lng": loc.get("lng"), "aprox": oculto,
        "aluguel": aluguel, "condominio": num(v.get("imv_preco_cond")), "iptu": num(v.get("imv_preco_iptu")),
        "total": aluguel + num(v.get("imv_preco_cond")), "area": num(v.get("imv_area_util") or v.get("imv_area_total")),
        "quartos": int(num(v.get("imv_qtd_dorm"))), "banheiros": int(num(v.get("imv_qtd_banheiros"))),
        "vagas": int(num(v.get("imv_qtd_vagas"))), "bairro": v.get("imv_bairro") or "", "cidade": v.get("imv_cidade") or "Niterói",
        "endereco": "" if oculto else " ".join(str(p) for p in (v.get("imv_endereco"), v.get("imv_end_numero")) if p),
        "fotos": fotos[:MAX_FOTOS], "titulo": (v.get("imv_titulo") or "")[:140], "criado": v.get("createdAt"),
        "descricao": (v.get("imv_obs") or "").strip(),
        "video": (v.get("imv_videourl") or "").strip() or None,
    }

def coletar_selfspin():
    perim = ler_perimetro()
    pontos = _next_data(f"{SELFSPIN}/imoveis/para-alugar/niteroi-rj").get("locations") or []
    alvo = [p for p in pontos if num(p.get("imv_preco_locacao")) and num(p["imv_preco_locacao"]) <= TOTAL_MAX
            and (p.get("imv_location") or {}).get("lat")
            and (no_perimetro(p["imv_location"]["lat"], p["imv_location"]["lng"], perim)
                 or no_escopo({"cidade": "Niterói", "bairro": (p.get("imv_location") or {}).get("bairro") or p.get("bairro") or "",
                               "lat": p["imv_location"]["lat"], "lng": p["imv_location"]["lng"]}))]
    itens = []
    for p in alvo:
        try:
            v = _next_data(f"{SELFSPIN}/imovel/apartamento/locacao/niteroi/rj/x/{p['imv_cod_gaia']}").get("imovel") or {}
        except Exception as e:
            log("Self Spin: erro no detalhe", p.get("imv_cod_gaia"), repr(e)[:80])
            continue
        it = selfspin_item(v)
        if it:
            itens.append(it)
        time.sleep(random.uniform(0.5, 1.0))
    log(f"Self Spin: {len(pontos)} imóveis no site, {len(alvo)} no perímetro até R$ {TOTAL_MAX}, {len(itens)} apartamentos")
    return itens

# ---------------- Imobiliárias do Rio com site próprio (Grande Tijuca e de Laranjeiras a Botafogo) ----------------
# Só se lê o que o robots.txt de cada site libera: mapa do site e página do imóvel.
# Ficaram de fora (estão na aba "Sites" da página, para busca à mão):
#  - RJC, Família Bacellar, Julio Bogoricin, Okre e os outros sites da plataforma Midas: recusam o servidor
#    da coleta com erro 403 (testado em 01/12/2026); o bloqueio não é contornado;
#  - CEMA, Miguez, Enjoy e Coutinho (o robots.txt barra o robô do Claude), Real Up (barra qualquer robô),
#    Privilégio (os dados só vêm por um endereço fechado a robôs) e MaisVeloz (catálogo com erro 503).
INFORCE_SITES = {   # o endereço de cada imóvel no mapa do site já traz preço, bairro, quartos e área
    "Nova Época": "https://www.novaepoca.com.br",
    "Aliança Viva": "https://www.aliancaviva.com.br",
}
LOPES_NT = "https://www.lopesnovatijuca.com.br"
SITES_RIO = {**INFORCE_SITES, "Lopes Nova Tijuca": LOPES_NT, "Lessa Imóveis": "https://www.lessaimoveis.com.br",
             "Notini": "https://notini.com.br"}
NOMES_BAIRRO = {"tijuca": "Tijuca", "maracana": "Maracanã", "vila-isabel": "Vila Isabel", "grajau": "Grajaú",
                "andarai": "Andaraí", "praca-da-bandeira": "Praça da Bandeira", "rio-comprido": "Rio Comprido",
                "estacio": "Estácio", "alto-da-boa-vista": "Alto da Boa Vista", "laranjeiras": "Laranjeiras",
                "cosme-velho": "Cosme Velho", "botafogo": "Botafogo", "flamengo": "Flamengo", "gloria": "Glória",
                "catete": "Catete", "fatima": "Fátima", "santa-teresa": "Santa Teresa", "copacabana": "Copacabana"}
AREA_RIO = list(NOMES_BAIRRO)
AREA_NOMES = {b.replace("-", " ") for b in AREA_RIO}
_RESIDENCIAL = r"(apartamento|cobertura|casa|casa-de-vila|casa-em-condominio|studio|loft|flat|kitnet-conjugado|kitnet|conjugado)"
IMOBRIO = DADOS / "imobrio.json"   # o que já foi lido de cada página (guardado no ramo estado)
IMOBRIO_REVER_H = 24 * 7    # relê a página de um imóvel conhecido a cada 7 dias (preço mudou? saiu do ar?)
IMOBRIO_POR_SITE = 120      # páginas de imóvel por site em cada rodada
IMOBRIO_POR_SITE_TUDO = 1300   # com --imob-tudo (carga inicial; cabe no tempo máximo da rodada)

def _locs(url):
    return re.findall(r"<loc>\s*(.*?)\s*</loc>", _get_html(url))

def _linhas(h):
    import html
    t = re.sub(r"<script.*?</script>|<style.*?</style>|<!--.*?-->", "", h, flags=re.S)
    return [l for l in (re.sub(r"\s+", " ", html.unescape(x)).strip() for x in re.sub(r"<[^>]+>", "\n", t).split("\n")) if l]

def _depois(L, rotulo):
    """Linha que vem logo depois de um rótulo ("Condomínio:" → "R$ 734,29")."""
    for i, l in enumerate(L[:-1]):
        if l.rstrip(": ").lower() == rotulo.lower():
            return L[i + 1]
    return ""

def _conta(L, palavra):
    for l in L:
        m = re.match(rf"(\d+)\s+{palavra}", l, re.I)
        if m:
            return int(m.group(1))
    return 0

def _item_rio(imob, codigo, url, venda, preco, **c):
    it = {"id": f"imob-{_slug(imob)}-{codigo}", "fonte": "Imobiliárias", "anunciante": imob, "url": url, "aprox": True,
          "aluguel": 0 if venda else preco, "condominio": 0.0, "iptu": 0, "total": 0, "area": 0.0, "quartos": 0,
          "banheiros": 0, "vagas": 0, "cidade": "Rio de Janeiro", "endereco": "", "fotos": [], "titulo": "", "descricao": "",
          "lat": None, "lng": None}
    it.update(c)
    if it["iptu"] >= 900 and it["iptu"] > 8 * (it["area"] or 0):   # alguns sites informam o IPTU do ano
        it["iptu"] = round(it["iptu"] / 12)
    if venda:
        it.update({"neg": "venda", "preco": preco})
    else:
        it["total"] = preco + (it["condominio"] or 0)
    return it

def _ld(h):
    """Objetos dos dados estruturados (JSON-LD) da página."""
    for j in re.findall(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', h, re.S):
        try:
            g = json.loads(j)
        except ValueError:
            continue
        yield from (g if isinstance(g, list) else g.get("@graph", [g]))

def inforce_dados(url):
    """O endereço da página já diz negócio, tipo, quartos, bairro, área e preço."""
    m = re.match(r".*/imovel/(venda|aluguel|locacao)\+([^+]+)\+(?:(\d+)-quartos?\+)?([^+]+)\+rio-de-janeiro\+rj\+(\d+)m2\+rs([\d.]+),\d+/(\d+)$", url)
    if not m or m.group(4) not in NOMES_BAIRRO or not re.fullmatch(_RESIDENCIAL, m.group(2)):
        return None
    return {"venda": m.group(1) == "venda", "tipo": tipo_imovel(m.group(2).replace("-", " ")), "quartos": int(m.group(3) or 0),
            "bairro": m.group(4), "area": float(m.group(5)), "preco": float(m.group(6).replace(".", "")), "cod": m.group(7)}

def inforce_item(h, imob, url):
    import html
    d = inforce_dados(url)
    if not d or not d["tipo"] or "Produto não encontrado" in h:   # o mapa guarda endereços já retirados
        return None
    L = _linhas(h)
    ini = next((i for i, l in enumerate(L) if re.match(r".+ para (venda|aluguel|locação) ", l, re.I)), 0)
    L = L[ini:]
    s = next((i for i, l in enumerate(L) if l.startswith("Sobre ")), None)
    desc = []
    if s is not None:
        for l in L[s + 1:]:
            if re.match(r"(Características do Im|Área Comum|Vídeo$|Localização do Im)", l):
                break
            desc.append(l)
    rua = next((l.split(":", 1)[1].strip() for l in L if l.startswith("Endereço:")), "")
    nome = NOMES_BAIRRO[d["bairro"]]
    condo = _brl(_depois(L, "Condomínio"))
    geo = re.search(r'latitude = "(-2\d\.\d+)";\s*var longitude = "(-4\d\.\d+)"', h)
    it = _item_rio(imob, d["cod"], url, d["venda"], d["preco"], tipo=d["tipo"], bairro=nome, endereco=rua,
                   condominio=condo if condo > 10 else 0.0, iptu=round(_brl(_depois(L, "IPTU Mensal"))), area=d["area"],
                   quartos=d["quartos"], banheiros=_conta(L, "banheiro"), vagas=_conta(L, "vaga"),
                   fotos=list(dict.fromkeys(re.findall(r"https://\w+\.inforcedata\.com\.br/api/image/\d+\.jpg", h)))[:MAX_FOTOS],
                   descricao=html.unescape("\n".join(desc)), titulo=f"{d['tipo']} em {nome}")
    if geo:
        it["lat"], it["lng"], it["aprox"] = float(geo.group(1)), float(geo.group(2)), False
    return it

def lopes_item(h, url):
    obj = next((o for o in _ld(h) if "RealEstateListing" in str(o.get("@type"))), None)
    if not obj:
        return None
    a = obj.get("about") or {}
    end = a.get("address") or {}
    of = (obj.get("offers") or [{}])
    of = of[0] if isinstance(of, list) else of
    venda, preco = "LeaseOut" not in str(of.get("businessFunction")), num(of.get("price"))
    bairro = end.get("addressLocality") or ""
    tipo = tipo_imovel((obj.get("name") or "").split(" à ")[0].split(" para ")[0])
    if not tipo or not preco or sem_acento(bairro) not in AREA_NOMES:
        return None
    L = _linhas(h)
    geo = a.get("geo") or {}
    area = a.get("floorSize") or {}
    cod = url.split("/imovel/")[1].split("/")[0]
    it = _item_rio("Lopes Nova Tijuca", cod, url, venda, preco, tipo=tipo, bairro=bairro, endereco=end.get("streetAddress") or "",
                   condominio=_brl(_depois(L, "Condomínio")), iptu=round(_brl(_depois(L, "IPTU"))), area=num(area.get("value")),
                   quartos=int(num(a.get("numberOfBedrooms"))), banheiros=int(num(a.get("numberOfBathroomsTotal"))),
                   vagas=int(num(a.get("numberOfParkingSpaces"))), fotos=(obj.get("image") or [])[:MAX_FOTOS],
                   titulo=(obj.get("name") or "")[:140], descricao=(obj.get("description") or "").strip(),
                   criado=obj.get("datePosted"))
    if geo.get("latitude"):
        it["lat"], it["lng"], it["aprox"] = num(geo["latitude"]), num(geo["longitude"]), False
    return it

def _ler_site_rio(nome, urls, parser, guardado, tudo, mapa_completo, get=None, rever_h=None, limite=None, pausa=(0.35, 0.7)):
    """Lê as páginas novas e as vencidas de um site. Devolve (nome, o que mudou, lidas, erro)."""
    agora_t = agora()
    novo = {}
    def vencido(u):
        g = guardado.get(u)
        if not g or not g.get("t"):
            return True
        prazo = (rever_h or IMOBRIO_REVER_H) if g.get("it") else 24 * 30
        return agora_t - datetime.fromisoformat(g["t"]) > timedelta(hours=prazo)
    conhecidas = {u for u, g in guardado.items() if g.get("site") == nome}
    todas = set(urls) | (set() if mapa_completo else conhecidas)
    fila = sorted((u for u in todas if vencido(u)),
                  key=lambda u: (guardado.get(u, {}).get("t") or "", urls.get(u, guardado.get(u, {}).get("p", 1)), u))
    lidas = falhas = 0
    i = 0
    limite = limite or (IMOBRIO_POR_SITE_TUDO if tudo else IMOBRIO_POR_SITE)
    while i < len(fila) and lidas < limite:
        u = fila[i]; i += 1
        try:
            h = (get or _get_html)(u)
            it = parser(h, u)
            novo[u] = {"site": nome, "t": iso(agora_t), "it": it, "p": urls.get(u, 1)}
            falhas = 0
        except SiteRecusou:
            log(f"Imobiliárias Rio: {nome} recusou a leitura (bloqueio do site); parei por aqui, sem insistir")
            falhas = 5
        except urllib.error.HTTPError as e:
            if e.code in (404, 410):
                novo[u] = {"site": nome, "t": iso(agora_t), "it": None, "p": urls.get(u, 1)}
            else:
                falhas += 1
        except Exception:
            falhas += 1
        lidas += 1
        if falhas >= 5:   # o site parou de responder: tenta na próxima
            break
        time.sleep(random.uniform(*pausa))
    # o que ainda não foi lido fica anotado para as próximas rodadas
    for u in fila[i:]:
        if u not in guardado:
            novo.setdefault(u, {"site": nome, "t": "", "it": None, "p": urls.get(u, 1)})
    for u, g in novo.items():
        g["d"] = guardado.get(u, {}).get("d") or iso(agora_t)   # quando o endereço apareceu pela primeira vez
    return nome, novo, lidas, "parou de responder" if falhas >= 5 else ""

# ---------------- Attria (portal que reúne anúncios de imobiliárias pequenas de Niterói e do Rio) ----------------
# As páginas de bairro (/venda/rj/niteroi/inga?page=2) mostram os anúncios com rua, quartos, vagas, área e preço.
# O robots.txt só fecha /filtros, ordenação e busca; páginas de bairro e paginação são abertas.
ATTRIA = "https://www.attria.com.br"
NOMES_NITEROI = {"inga": "Ingá", "sao-domingos": "São Domingos", "icarai": "Icaraí", "centro": "Centro", "boa-viagem": "Boa Viagem",
                 "gragoata": "Gragoatá", "sao-francisco": "São Francisco", "charitas": "Charitas", "santa-rosa": "Santa Rosa",
                 "pe-pequeno": "Pé Pequeno", "vital-brazil": "Vital Brazil", "fonseca": "Fonseca", "largo-da-batalha": "Largo da Batalha"}
ATTRIA_PAGINAS_MAX = 60
# A data de publicação só aparece na página do anúncio ("Publicação no Attria: 07/12/2026"). Amostra de dez/2026:
# o aluguel é quase todo recente, mas na venda há anúncios de 2022 a 2025 ainda no ar. Lemos a data uma vez por
# anúncio (no máximo ATTRIA_DATAS_POR_RODADA por rodada) e o site deixa de fora os mais velhos que ATTRIA_IDADE_MAX dias.
ATTRIA_DATAS_POR_RODADA = 700
ATTRIA_DATAS_TEMPO = 12 * 60   # e no máximo 12 min (a tarefa do PC tem limite de 1 h para tudo desde 20/12/2026)
ATTRIA_IDADE_MAX = {"aluguel": 180, "venda": 365}

def attria_detalhe(url):
    """Da página do anúncio ("Outras informações", descrição, responsável): data de publicação (ISO, "" se não
    achar), todas as fotos (a lista de bairro só traz a capa), área, condomínio, IPTU, descrição e imobiliária."""
    import html as H
    h = _get_html(url)
    m = re.search(r"Publica\w+ no Attria:</span>\s*(\d\d)/(\d\d)/(\d{4})", h)
    pub = iso(datetime(int(m[3]), int(m[2]), int(m[1]), 12, tzinfo=timezone.utc)) if m else ""
    fotos = list(dict.fromkeys(re.findall(r'https://images\.attria\.com\.br/[^"\'\s>)]+/rs:fill:730:549/[^"\'\s>)]+', h)))
    def campo(rot):
        c = re.search(r"<li><span>" + rot + r":</span>\s*([^<]+)</li>", h)
        return c.group(1).strip() if c else ""
    det = {"pub": pub, "fotos": fotos[:MAX_FOTOS]}
    a = re.search(r"([\d.]+,\d+)", campo("Área"))
    if a: det["area"] = num(a.group(1).replace(".", "").replace(",", "."))
    if campo("Condomínio"): det["condominio"] = _brl(campo("Condomínio"))
    if campo("IPTU"): det["iptu"] = round(_brl(campo("IPTU")))
    d = re.search(r'desc-headline">Descrição</h3>\s*<div>(.*?)</div>', h, re.S)
    if d:
        t = re.sub(r"<br\s*/?>", "\n", d.group(1))
        t = re.sub(r"<[^>]+>", " ", t)
        det["descricao"] = re.sub(r"\n\s*\n+", "\n\n", re.sub(r"[ \t]+", " ", H.unescape(t))).strip()[:4000]
    q = re.search(r'href="https://www\.attria\.com\.br/imobiliarias/[^"]+"\s*>\s*<img[^>]+title="([^"]+)"', h)
    if q: det["quem"] = H.unescape(q.group(1)).strip()
    return det

def _attria_aplica(it, det):
    """Junta ao anúncio da lista o que veio da página dele."""
    if det.get("pub") and det["pub"] != "?":
        it["criado"] = det["pub"]
    if len(det.get("fotos") or []) > len(it.get("fotos") or []):
        it["fotos"] = det["fotos"]
    if det.get("area") and not it.get("area"):
        it["area"] = det["area"]
    if det.get("condominio"):
        it["condominio"] = det["condominio"]
    if det.get("iptu"):
        it["iptu"] = det["iptu"] if not (det["iptu"] >= 900 and det["iptu"] > 8 * (it.get("area") or 0)) else round(det["iptu"] / 12)
    if det.get("descricao"):
        it["descricao"] = det["descricao"]
    if det.get("quem"):
        it["via"] = det["quem"]
    if it.get("neg") != "venda":
        it["total"] = (it.get("aluguel") or 0) + (it.get("condominio") or 0)
    return it

def _attria_prioridade(it):
    """Quem lê a página primeiro: aluguel antes de venda; dentro da faixa e de 2 a 4 quartos antes do resto."""
    venda = it.get("neg") == "venda"
    faixa = (it.get("preco") or 0) <= 450_000 if venda else (it.get("aluguel") or 0) <= 3500
    quartos = 2 <= (it.get("quartos") or 0) <= 4
    perto = sem_acento(it.get("bairro") or "") in ("inga", "sao domingos", "icarai", "centro", "gragoata", "boa viagem")
    return (venda, not faixa, not quartos, not perto)

def attria_cartoes(h, neg, bairro, cidade):
    itens = []
    for art in h.split('<article class="listing-item listing-card">')[1:]:
        art = art.split("</article>")[0]
        m = re.search(r'href="(https://www\.attria\.com\.br/imovel/[^"]+/([0-9a-f\-]{36}))"', art)
        t = re.search(r'title="([^"]+)"', art)
        if not m or not t:
            continue
        titulo = t.group(1)
        tipo = tipo_imovel(re.split(r" com | à | para ", titulo)[0])
        L = _linhas(art)
        txt = " | ".join(L)
        preco = _brl(next((x for x in L if re.match(r"R\$\s*[\d.]+,\d\d", x)), ""))
        if not tipo or not preco:
            continue
        rua = ""
        for i, l in enumerate(L):
            if sem_acento(l) == sem_acento(bairro) and i:
                rua = L[i - 1].rstrip(".").strip()
                if re.search(r"m²|quartos?\b|à venda|aluguel", rua):   # anúncio sem rua: a linha de antes é o título
                    rua = ""
                break
        q = re.search(r"(\d+) quartos?", titulo)
        a = re.search(r"([\d.]+(?:,\d+)?)\s*m²", titulo)
        v = re.search(r"Vagas?:\s*\|?\s*(\d+)", txt)
        foto = re.search(r'<img[^>]+src="(https://images\.attria\.com\.br/[^"]+)"', art)
        venda = neg == "venda"
        it = _item_rio("Attria", m.group(2), m.group(1), venda, preco, tipo=tipo, bairro=bairro, cidade=cidade, endereco=rua[:80],
                       area=num((a.group(1) if a else "0").replace(".", "").replace(",", ".")), quartos=int(q.group(1)) if q else 0,
                       vagas=int(v.group(1)) if v else 0, fotos=[foto.group(1)] if foto else [], titulo=titulo[:140])
        itens.append(it)
    return itens

def atualizar_attria(guardado):
    """Lê as páginas de bairro do perímetro (venda e aluguel). Devolve (quantos anúncios, grupos que falharam)."""
    agora_t, vistos, falhas, total, datas = iso(agora()), set(), [], 0, 0
    for cid, lista in sorted(BAIRROS_BUSCA.items()):
        cidade = CIDADE_NOME.get(cid, cid)
        for b in lista:
            if cid == "rio-de-janeiro" and b not in AREA_RIO:
                continue   # no Rio só a Grande Tijuca e de Laranjeiras a Botafogo
            bairro = (NOMES_BAIRRO if cid == "rio-de-janeiro" else NOMES_NITEROI).get(b) or b.replace("-", " ").title()
            for neg in ("venda", "aluguel"):
                grupo, novos, ok, primeira = f"{neg}|{cid}|{b}", {}, True, None
                for pg in range(1, ATTRIA_PAGINAS_MAX + 1):
                    try:
                        h = _get_html(f"{ATTRIA}/{neg}/rj/{cid}/{b}" + (f"?page={pg}" if pg > 1 else ""))
                    except urllib.error.HTTPError as e:
                        ok = e.code == 404   # sem página (bairro que o Attria não tem, ou fim da lista)
                        if e.code in (401, 403, 429):   # o site recusa o servidor: para por aqui, sem insistir
                            log(f"Imobiliárias Rio: Attria recusou a leitura (HTTP {e.code}); parei")
                            return total, falhas + [grupo]
                        break
                    except Exception:
                        ok = False; break
                    L = attria_cartoes(h, neg, bairro, cidade)
                    if not L or (primeira and L[0]["url"] == primeira):
                        break
                    primeira = primeira or L[0]["url"]
                    for it in L:
                        novos[it["url"]] = it
                    time.sleep(random.uniform(0.4, 0.8))
                if not ok:
                    falhas.append(grupo); continue   # leitura incompleta: não tira nada deste grupo
                for u in [u for u, g in guardado.items() if g.get("site") == "Attria" and g.get("g") == grupo and u not in novos]:
                    del guardado[u]
                for u, it in novos.items():
                    antigo = guardado.get(u) or {}
                    det = antigo.get("det") or ({"pub": antigo["pub"], "fotos": antigo.get("fotos") or [], "velho": 1} if antigo.get("pub") else {})
                    if det:
                        _attria_aplica(it, det)
                    guardado[u] = {"site": "Attria", "t": agora_t, "it": it, "p": 1 if neg == "venda" else 0, "g": grupo,
                                   "d": antigo.get("d") or agora_t, **({"det": det} if det else {})}
                total += len(novos)
    # 2ª passada: a página de cada anúncio (data, condomínio, IPTU, descrição), no máximo ATTRIA_DATAS_POR_RODADA por
    # rodada, começando pelo que interessa. Quem só tinha a data (leitura antiga) é relido depois dos que não têm nada.
    fila = [(g.get("det", {}).get("velho", 0) if g.get("det") else -1, _attria_prioridade(g["it"]), u)
            for u, g in guardado.items() if g.get("site") == "Attria" and g.get("it") and (not g.get("det") or g["det"].get("velho"))
            and not (g["it"].get("neg") == "venda" and (g["it"].get("preco") or 0) > VENDA_MAX)]   # acima do teto o site não mostra
    t0 = time.time()
    for _, _, u in sorted(fila)[:ATTRIA_DATAS_POR_RODADA]:
        if time.time() - t0 > ATTRIA_DATAS_TEMPO:
            break
        g = guardado[u]
        try:
            det = attria_detalhe(u)
            det["pub"] = det["pub"] or "?"
        except urllib.error.HTTPError as e:
            if e.code in (401, 403, 429):
                log(f"Attria: recusou a página do anúncio (HTTP {e.code}); parei as páginas por aqui"); break
            det = {"pub": "?"} if e.code == 404 else None
        except Exception:
            det = None
        datas += 1
        if det:
            g["det"] = det; _attria_aplica(g["it"], det)
        time.sleep(random.uniform(0.8, 1.5))
    log(f"Imobiliárias Rio: Attria: {total} anúncios lidos, {datas} páginas de anúncio lidas"
        + (f" (faltam {max(0, len(fila) - datas)})" if len(fila) > datas else "")
        + (f"; falharam {len(falhas)} grupos" if falhas else ""))
    return total, falhas

# ---------------- Lessa Imóveis (Niterói) ----------------
# A lista de cada categoria (/imovel/venda/apartamento/niteroi/?pag=2) mostra o anúncio inteiro; o site é aberto a robôs.
LESSA = "https://www.lessaimoveis.com.br"
LESSA_CATEGORIAS = [("venda", "apartamento", "niteroi"), ("venda", "cobertura", "niteroi"), ("venda", "casa", "niteroi"),
                    ("venda", "apartamento", "rio-de-janeiro"), ("locacao", "apartamento", "niteroi"), ("locacao", "casa", "niteroi")]

def _get_html_cs(url):
    """Como _get_html, mas respeitando a codificação que o site declara (o da Lessa é iso-8859-1)."""
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "pt-BR,pt;q=0.9"})
    with urllib.request.urlopen(req, timeout=40) as r:
        raw = r.read(); cs = r.headers.get_content_charset() or "iso-8859-1"
    return raw.decode(cs, "replace")

def lessa_cartoes(h):
    import html as H
    itens = []
    pos = [m.start() for m in re.finditer(r'<p class="imovelcard__info__ref">', h)]
    for k, i in enumerate(pos):
        ant = pos[k - 1] if k else 0
        antes, bloco = h[ant:i], h[i:(pos[k + 1] if k + 1 < len(pos) else len(h))]
        link = re.findall(r'href="(/imovel/(\d+)/[^"]+)"', antes)
        ref = re.match(r'<p class="imovelcard__info__ref"><strong>Ref: (\w+)</strong>\s*-\s*([^<]+)</p>', bloco)
        neg = re.findall(r'imovelcard__info__tag">([^<]+)<', antes + bloco[:300])
        local = re.findall(r'imovelcard__info__local">([^<]+)<', antes)
        if not (link and ref and local and neg):
            continue
        tipo = tipo_imovel(H.unescape(ref.group(2)).strip())
        preco = _brl((re.search(r'imovelcard__valor__valor"><span>R\$</span>\s*([\d.,]+)', bloco) or [0, ""])[1])
        if not tipo or not preco:
            continue
        bairro, _, cidade = H.unescape(local[-1]).partition(",")
        cidade = cidade.split("/")[0].strip()
        def n(rot):
            m = re.search(r"<b>(\d+)</b>\s*<span>" + rot, bloco)
            return int(m.group(1)) if m else 0
        area = re.search(r"<b>([\d.,]+)\s*m&sup2;</b>\s*&Uacute;til", bloco) or re.search(r"<b>([\d.,]+)\s*m&sup2;</b>", bloco)
        foto = re.findall(r'(?:data-src|src)="(https?://[^"]+\.(?:jpe?g|png|webp)[^"]*)"', antes)
        venda = neg[-1].strip().lower() == "venda"
        url = LESSA + link[-1][0]
        it = _item_rio("Lessa Imóveis", ref.group(1), url, venda, preco, tipo=tipo, bairro=bairro.strip(), cidade=cidade,
                       area=num((area.group(1) if area else "0").replace(".", "").replace(",", ".")), quartos=n("Dormit"),
                       banheiros=n("Banheiro"), vagas=n("Vaga"), fotos=foto[-1:], titulo=f"{tipo} em {bairro.strip()}")
        itens.append(it)
    return itens

def atualizar_lessa(guardado):
    agora_t, falhas, total = iso(agora()), [], 0
    for neg, tipo, cid in LESSA_CATEGORIAS:
        grupo, novos, ok = f"{neg}|{tipo}|{cid}", {}, True
        for pg in range(1, 30):
            try:
                h = _get_html_cs(f"{LESSA}/imovel/{neg}/{tipo}/{cid}/?pag={pg}")
            except urllib.error.HTTPError as e:
                ok = e.code == 404; break
            except Exception:
                ok = False; break
            L = lessa_cartoes(h)
            tot = re.search(r"P&aacute;gina (\d+) de (\d+)", h) or re.search(r"Página (\d+) de (\d+)", h)
            for it in L:
                novos[it["url"]] = it
            if not L or not tot or int(tot.group(1)) >= int(tot.group(2)):
                break
            time.sleep(random.uniform(0.4, 0.8))
        if not ok:
            falhas.append(grupo); continue
        for u in [u for u, g in guardado.items() if g.get("site") == "Lessa Imóveis" and g.get("g") == grupo and u not in novos]:
            del guardado[u]
        for u, it in novos.items():
            antigo = guardado.get(u) or {}
            guardado[u] = {"site": "Lessa Imóveis", "t": agora_t, "it": it, "p": 1 if neg == "venda" else 0, "g": grupo, "d": antigo.get("d") or agora_t}
        total += len(novos)
    log(f"Imobiliárias Rio: Lessa Imóveis: {total} anúncios lidos" + (f"; falharam {falhas}" if falhas else ""))
    return total, falhas

# ---------------- Notini (Rio, só venda: Tijuca, Grajaú, Maracanã etc.) ----------------
# Site da plataforma Praedium. O robots.txt só fecha /busca-imoveis.html (e alguns robôs de SEO pelo nome); a lista
# /imoveis/a-venda e a página de cada imóvel ficam abertas. São poucos anúncios (~45): lê a lista para saber os endereços
# e a página de cada imóvel (condomínio e IPTU só aparecem nela), relendo a cada 7 dias como as outras imobiliárias do Rio.
NOTINI = "https://notini.com.br"

NOTINI_POR_RODADA = 12      # páginas de imóvel lidas por rodada (o resto fica na fila para as próximas)
NOTINI_PAUSA = (3.0, 5.0)   # o site tem barreira anti-robô (AWS WAF) que disparou com ~90 leituras em poucos minutos

def _notini_get(url):
    try:
        return _get_html(url)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403, 405, 429) or "captcha" in str(e.headers.get("x-amzn-waf-action") or "").lower():
            raise SiteRecusou(f"HTTP {e.code}")
        raise

# Ela já olhou tudo o que estava no ar em 16/12/2026 (o maior código era 45). O código do Notini é sequencial:
# só entram os anúncios com código maior, e basta a 1ª página da lista (mais recentes primeiro).
NOTINI_DESDE_ID = 45

def notini_urls():
    urls = {}
    for pg in range(1, 2):
        h = _notini_get(f"{NOTINI}/imoveis/a-venda?ordernar-por=mais-recentes" + (f"&pagina={pg}" if pg > 1 else ""))
        achados = [m[0] for m in re.findall(r'href="(/imovel/[^"#?]+-id-(\d+))"', h) if int(m[1]) > NOTINI_DESDE_ID]
        novos = [NOTINI + a for a in dict.fromkeys(achados) if NOTINI + a not in urls]
        if not novos:
            break
        urls.update({u: 1 for u in novos})
        time.sleep(random.uniform(*NOTINI_PAUSA))
    return urls

def notini_item(h, url):
    import html
    L = _linhas(h)
    cab = next((i for i, l in enumerate(L) if re.match(r"\w+(?: \w+)* à Venda com ", l)), None)
    if cab is None:
        return None   # página sem anúncio (retirado)
    titulo = L[cab]
    tipo = tipo_imovel(titulo.split(" à Venda")[0])
    preco = _brl(next((l for l in L[cab:cab + 4] if l.startswith("por R$")), "").replace("por ", ""))
    local = L[cab + 2] if cab + 2 < len(L) else ""
    rua, _, resto = local.rpartition(" - ") if " - " in local else ("", "", local)
    bairro = resto.split(",")[0].strip()
    if not tipo or not preco or not bairro:
        return None
    def n(rot, de=titulo):
        m = re.search(rf"(\d+) {rot}", de)
        return int(m.group(1)) if m else 0
    area = re.search(r"^([\d.]+(?:,\d+)?) m² Área útil", "\n".join(L), re.M) or re.search(r"(\d+(?:,\d+)?)m²", titulo)
    cod = re.search(r"-id-(\d+)$", url)
    desc = []
    for i, l in enumerate(L):
        if l.startswith("Somatória da área"):
            for x in L[i + 1:]:
                if re.match(r"(Quer mais informações|Bem estar|Segurança|Lazer e natureza|Infraestrutura|Compartilhe)", x):
                    break
                desc.append(x)
            break
    fotos = list(dict.fromkeys(re.findall(r"https://cdn3\.praedium\.com\.br/\d+\w+/\d+/\w+_md\.jpg", h)))[:MAX_FOTOS]
    it = _item_rio("Notini", cod.group(1) if cod else _slug(url[-20:]), url, True, preco, tipo=tipo, bairro=bairro, endereco=rua.strip(),
                   condominio=_brl(_depois(L, "Condomínio")), iptu=round(_brl(_depois(L, "IPTU"))),
                   area=num((area.group(1) if area else "0").replace(".", "").replace(",", ".")),
                   quartos=n("quartos?"), banheiros=n("banheiros?"), vagas=n("vagas?"), fotos=fotos,
                   descricao=html.unescape("\n".join(desc))[:3000], titulo=f"{tipo} em {bairro}"[:140])
    return it

def atualizar_imob_rio(tudo=False):
    """Atualiza o que se sabe das imobiliárias do Rio. Devolve a lista de sites que falharam."""
    from concurrent.futures import ThreadPoolExecutor
    guardado = carregar(IMOBRIO, {})
    falhas, planos = [], []
    for nome, site in INFORCE_SITES.items():
        try:
            urls = {}
            for u in _locs(site + "/sitemap-1.xml"):
                d = inforce_dados(u)
                if d and (not d["venda"] or d["preco"] <= VENDA_MAX):
                    urls[u] = 1 if d["venda"] else 0
            if not urls:
                raise RuntimeError("mapa vazio")
            planos.append((nome, urls, lambda h, u, n=nome: inforce_item(h, n, u), True, {}))
        except Exception as e:
            log(f"Imobiliárias Rio: {nome} sem mapa do site: {repr(e)[:80]}"); falhas.append(nome)
    try:
        urls = {u: 1 for u in _locs(LOPES_NT + "/property-sitemap1.xml") if "/imovel/" in u}
        if not urls:
            raise RuntimeError("mapa vazio")
        planos.append(("Lopes Nova Tijuca", urls, lopes_item, True, {}))
    except Exception as e:
        log(f"Imobiliárias Rio: Lopes Nova Tijuca sem mapa do site: {repr(e)[:80]}"); falhas.append("Lopes Nova Tijuca")

    try:
        urls = notini_urls()   # pode vir vazia: nada novo desde o código 45
        planos.append(("Notini", urls, notini_item, True, {"get": _notini_get, "limite": NOTINI_POR_RODADA, "pausa": NOTINI_PAUSA}))
    except Exception as e:
        log(f"Imobiliárias Rio: Notini sem lista do site: {repr(e)[:80]}"); falhas.append("Notini")

    with ThreadPoolExecutor(len(planos) or 1) as p:   # um site por linha de execução, cada um no seu ritmo
        resultados = list(p.map(lambda q: _ler_site_rio(q[0], q[1], q[2], guardado, tudo, q[3], **q[4]), planos))
    for (nome, urls, _, completo, _x), (_, novo, lidas, erro) in zip(planos, resultados):
        if completo:   # o mapa lista tudo: o que saiu dele saiu do ar
            for u in [u for u, g in guardado.items() if g.get("site") == nome and u not in urls]:
                del guardado[u]
        guardado.update(novo)
        if erro:
            falhas.append(nome)
        do_site = [g for g in guardado.values() if g["site"] == nome]
        log(f"Imobiliárias Rio: {nome}: {lidas} páginas lidas, {sum(1 for g in do_site if g.get('it'))} imóveis, "
            f"{sum(1 for g in do_site if not g.get('t'))} na fila" + (f" ({erro})" if erro else ""))
    # Attria saiu da coleta: o servidor do GitHub recebe HTTP 403 (sem contornar); fica na aba Sites
    for nome, f in (("Lessa Imóveis", atualizar_lessa),):
        try:
            if f(guardado)[1]:
                falhas.append(nome)
        except Exception as e:
            log(f"Imobiliárias Rio: {nome} falhou:", repr(e)[:120]); falhas.append(nome)
    salvar(IMOBRIO, guardado)
    return falhas

# ---------- imobiliárias do Rio no sistema Midas (lidas no PC: recusam o servidor do GitHub) ----------
# Lidas pelo mapa do site (sitemap) e pela página de cada imóvel; a busca do site (protegida por chave) não é usada.
# Roda no PC (caixa-lista/baixar_caixa.py), que envia caixa_lista/imobrio_pc.json pelo ramo "caixa".
MIDAS_SITES = {"RJC Imobiliária": "https://www.rjcimobiliaria.com.br", "Família Bacellar": "https://www.familiabacellar.com.br",
               "Julio Bogoricin": "https://www.juliobogoricin.com", "Simões & Fernandes": "https://www.simoesefernandesimoveis.com.br",
               "Solange Azevedo": "https://www.solangeazevedoimoveis.com.br", "Walker Imobiliária": "https://www.walkerimobiliaria.com.br",
               "Adilza Imóveis": "https://www.adilzaimoveis.com.br", "Melhores Imóveis no Rio": "https://www.melhoresimoveisnorio.com.br",
               "Okre Imóveis": "https://www.okreimoveis.com.br", "Diluane": "https://www.diluanenegociosimobiliarios.com",
               "Nº1 Gestão Imobiliária": "https://www.n1gestaoimobiliaria.com.br"}
MIDAS_TIPOS = {"apartamento": "Apartamento", "cobertura": "Apartamento", "kitnet": "Apartamento", "studio": "Apartamento",
               "casa": "Casa", "casa-de-vila": "Casa"}
IMOBPC = BASE / "caixa_lista" / "imobrio_pc.json"
UA_PC = "amsa-imoveis/1.0 (busca pessoal de imoveis)"

def _get_pc(url):
    import gzip
    req = urllib.request.Request(url, headers={"User-Agent": UA_PC, "Accept-Encoding": "gzip", "Accept-Language": "pt-BR,pt;q=0.9"})
    with urllib.request.urlopen(req, timeout=40) as r:
        raw = r.read()
        if (r.headers.get("Content-Encoding") or "").lower() == "gzip":
            raw = gzip.decompress(raw)
    return raw.decode("utf8", "replace")

def midas_item(h, url, imob):
    import html
    L = _linhas(h)
    i0 = next((i for i, l in enumerate(L) if l.startswith("Código do Im")), None)
    if i0 is None:
        return None
    def valor(*rotulos):   # dois modelos de página: "Venda:" "R$ 200.000,00" ou "Venda" "R$" "250.000,00"
        for k in range(i0 + 1, min(len(L) - 1, i0 + 60)):
            if L[k].rstrip(": ") in rotulos:
                v = L[k + 1]
                if v.strip() == "R$" and k + 2 < len(L): v = L[k + 2]
                if re.search(r"\d", v): return _brl(v), L[k].rstrip(": ")
        return 0.0, ""
    preco, rot = valor("Venda", "Aluguel", "Locação")
    venda = rot == "Venda"
    if not preco:
        return None
    m = re.search(r"/imoveis/(venda|aluguel)/([a-z-]+)/rj/rio-de-janeiro/([a-z-]+)", url)
    cam = re.search(r"/imovel/([^/]+)/([A-Za-z0-9-]+)/?$", url)
    cod = cam.group(2) if cam else re.sub(r"\W+", "", url[-12:])
    tipo_l = next((L[k + 2] for k in range(max(0, i0 - 10), i0) if L[k] in ("Venda", "Aluguel") and k + 2 < i0), "")
    tipo = "Casa" if re.search(r"casa", tipo_l, re.I) else "Apartamento" if re.search(r"apartamento|cobertura|kitnet|studio|flat|loft", tipo_l, re.I) else ""
    if not tipo:
        return None
    bairro_l = L[i0 - 2] if i0 >= 2 else ""
    bairro = NOMES_CX.get(sem_acento(bairro_l), bairro_l)
    rua = ""
    for l in L[i0:i0 + 8]:
        mm = re.match(r"(.+?), ([^,]+), Rio de Janeiro - RJ$", l)
        if mm and re.match(r"(rua|r\.|av|avenida|travessa|estrada|praça|largo|ladeira|boulevard)\b", mm.group(1), re.I):
            rua = mm.group(1); break
    area = 0.0
    for l in L:
        mm = re.match(r"([\d.,]+)\s*m² de área (útil|privativa|total)", l, re.I)
        if mm: area = _brl(mm.group(1)) or num(mm.group(1).replace(",", ".")); break
    def ficha(rotulo):   # 2º modelo: "Dormitório(s)" "1", "Área Útil" "50 m²"
        for k in range(i0, len(L) - 1):
            if re.match(rotulo, L[k], re.I) and re.match(r"[\d.,]+( m²)?$", L[k + 1]): return _brl(L[k + 1].replace(" m²", ""))
        return 0
    if not area: area = ficha(r"Área (Útil|Privativa)$") or ficha(r"Área Total$")
    n_quartos = _conta(L[i0:], "Quarto") or int(ficha(r"Dormitório\(s\)$|Quartos?$"))
    n_banh = _conta(L[i0:], "Banheiro") or int(ficha(r"Banheiro\(s\) ao total$"))
    n_vagas = _conta(L[i0:], "Vaga") or int(ficha(r"Vagas?( de garagem)?:?$"))
    desc = []
    s0 = next((k for k, l in enumerate(L) if l == "Descrição do Imóvel"), None)
    if s0 is not None:
        for l in L[s0 + 1:]:
            if l.startswith("Mais informações do Im") or l.startswith("Localização do Im"): break
            desc.append(l)
    og = re.search(r'og:image" content="[^"]*/imoveis/fotos/(\d+)/', h)
    fotos = []
    if og:
        fotos = list(dict.fromkeys(f for f in re.findall(r"https://fotosmd\.sitemidas\.com\.br/midasweb/arquivos/\d+/imoveis/fotos/%s/img/\d+_G\d+\.jpg" % og.group(1), h)))
    titulo = re.search(r'og:title" content="([^"]*)', h)
    geo = re.search(r"(-2[23]\.\d{4,})\s*,\s*(-4[23]\.\d{4,})", h)
    condo = valor("Condomínio")[0]
    it = _item_rio(imob, cod, url, venda, preco, tipo=tipo, bairro=bairro, endereco=rua,
                   condominio=condo if condo > 10 else 0.0, iptu=(lambda v: v if v >= 20 else 0)(round(valor("IPTU")[0])), area=area,
                   quartos=n_quartos, banheiros=n_banh, vagas=n_vagas,
                   fotos=fotos[:MAX_FOTOS], descricao=html.unescape("\n".join(desc)),
                   titulo=html.unescape(titulo.group(1)).split(" - ")[0].strip() if titulo else f"{tipo} em {bairro}")
    if geo:
        it["lat"], it["lng"] = float(geo.group(1)), float(geo.group(2))   # o site avisa que o ponto é aproximado
    return it

def atualizar_midas(guardado, tudo=False, so=None):
    """Roda no PC. Lê o mapa de cada site, relê só o que é novo ou mudou (lastmod) e devolve o que falhou."""
    from concurrent.futures import ThreadPoolExecutor
    padrao = re.compile(r"/sitemap/imoveis/(venda|aluguel)/(%s)/rj/rio-de-janeiro/(%s)\.xml$" % ("|".join(MIDAS_TIPOS), "|".join(NOMES_BAIRRO)))
    falhas, planos = [], []
    for nome, site in MIDAS_SITES.items():
        if so and nome not in so: continue
        try:
            idx = re.findall(r"<loc>\s*(.*?)\s*</loc>", _get_pc(site + "/sitemap.xml"))
            urls = {}
            for sm in (u for u in idx if padrao.search(u)):
                xml = _get_pc(sm)
                for loc, mod in re.findall(r"<loc>\s*([^<]*/imovel/[^<]*?)\s*</loc>\s*(?:<lastmod>\s*([^<]*)\s*</lastmod>)?", xml):
                    urls[loc] = 1 if "/venda/" in sm else 0
                    g = guardado.get(loc)
                    if g and g.get("t") and mod and mod[:19] > g["t"][:19]:
                        g["t"] = ""   # mudou desde a última leitura: relê
            planos.append((nome, urls, lambda h, u, n=nome: midas_item(h, u, n), True))
        except Exception as e:
            log(f"Midas: {nome} sem mapa do site: {repr(e)[:80]}"); falhas.append(nome)
    with ThreadPoolExecutor(len(planos) or 1) as p:
        resultados = list(p.map(lambda q: _ler_site_rio(q[0], q[1], q[2], guardado, tudo, q[3], get=_get_pc, rever_h=24 * 60), planos))
    for (nome, urls, _, _c), (_, novo, lidas, erro) in zip(planos, resultados):
        for u in [u for u, g in guardado.items() if g.get("site") == nome and u not in urls]:
            del guardado[u]
        guardado.update(novo)
        if erro: falhas.append(nome)
        do_site = [g for g in guardado.values() if g["site"] == nome]
        log(f"Midas: {nome}: {lidas} páginas lidas, {sum(1 for g in do_site if g.get('it'))} imóveis, {sum(1 for g in do_site if not g.get('t'))} na fila")
    return falhas

# ---------------- Outras imobiliárias lidas no PC (CEMA, Lopes Enjoy, Miguez, MaisVeloz, Paiva) ----------------
# robots.txt conferido em 05/12/2026: os cinco liberam o que é lido aqui (busca por bairro e página do imóvel).
# Ficam de fora: Real Up e Spin (o robots.txt barra qualquer robô) e Privilégio (o preço só vem por /api/, fechado a robôs).
#  - CEMA: a busca de cada bairro já traz os anúncios ativos com todos os dados (preço, condomínio, IPTU, coordenadas);
#  - Lopes Enjoy: mapa do site (com data de alteração) e página de cada imóvel;
#  - Miguez: a busca de cada bairro mostra 18 por vez; é dividida por faixa de preço até cada faixa caber numa página;
#  - MaisVeloz: só venda (as páginas de bairro são de venda; o aluguel só sai pela busca feita no navegador);
#    a rua vem da página do imóvel, lida uma vez;
#  - Paiva Soluções (Niterói): mapa do site e página de cada imóvel.
PC_SITES = {"CEMA": "https://www.cemaimobiliaria.com.br", "Lopes Enjoy": "https://enjoyimoveis.com.br",
            "Miguez": "https://miguezimobiliaria.com.br", "MaisVeloz": "https://maisvelozimoveis.com.br",
            "Paiva Soluções": "https://paivasolucoesimobiliarias.com.br"}
PC_ALUGUEL_MAX = 15000

def _pausa():
    time.sleep(random.uniform(0.4, 0.8))

def _bairro_rio(nome):
    """Nome do bairro com acento, se for um dos bairros do Rio que a busca cobre."""
    s = sem_acento(nome).replace("-", " ")
    return next((v for k, v in NOMES_BAIRRO.items() if k.replace("-", " ") == s), None)

def _bairro_niteroi(nome):
    s = sem_acento(nome).replace("-", " ")
    return next((v for k, v in NOMES_NITEROI.items() if k.replace("-", " ") == s or sem_acento(v) == s), None)

def _pc_lista(guardado, nome, achados):
    """Fontes lidas pela busca: o que a busca mostrou substitui o que havia; o que sumiu sai."""
    t = iso(agora())
    for u in [u for u, g in guardado.items() if g.get("site") == nome and u not in achados]:
        del guardado[u]
    for u, it in achados.items():
        g = guardado.get(u) or {}
        guardado[u] = {"site": nome, "t": t, "it": it, "p": 1, "d": g.get("d") or t}

def cema_ler():
    base = PC_SITES["CEMA"]
    achados = {}
    for slug, bairro in NOMES_BAIRRO.items():
        p = 1
        while True:
            try:
                h = _get_pc(f"{base}/imoveis/rj/rio-de-janeiro/{slug}" + (f"?page={p}" if p > 1 else ""))
            except urllib.error.HTTPError as e:
                if e.code == 404: break   # bairro sem página no site
                raise
            i = h.find("InstantSearchInitialResults")
            d, _ = json.JSONDecoder().raw_decode(h, h.find("{", i))
            r = d["properties"]["results"][0]
            for x in r["hits"]:
                if _bairro_rio(x.get("location_neighborhood") or "") != bairro or x.get("stage") not in (None, "active"):
                    continue
                tipo = tipo_imovel(x.get("property_type"))
                preco = num(x.get("price"))
                if not tipo or not preco or x.get("priceVisibility") not in (None, "public"):
                    continue
                venda = x.get("listing_type") == "sale"
                cod = x.get("listingCode") or x.get("id")
                url = f"{base}/imovel/x/{cod}"   # o site redireciona para o endereço completo
                it = _item_rio("CEMA", cod, url, venda, preco, tipo=tipo, bairro=bairro, endereco=x.get("street") or "",
                               condominio=num(x.get("condoFee")), iptu=round(num(x.get("propertyTax"))),
                               area=num(x.get("property_area_total")), quartos=int(num(x.get("property_bedrooms"))),
                               banheiros=int(num(x.get("property_bathrooms"))), vagas=int(num(x.get("property_parking_spots"))),
                               fotos=(x.get("imageUrls") or [])[:MAX_FOTOS], titulo=(x.get("title") or "").strip(),
                               descricao=(x.get("description") or "").strip())
                c = x.get("coordinates") or []
                if len(c) == 2:
                    it["lat"], it["lng"] = float(c[0]), float(c[1])
                achados[url] = it
            if p >= r.get("nbPages", 1) or not r["hits"]:
                break
            p += 1
            _pausa()
        _pausa()
    return achados

def enjoy_item(h, url):
    import html
    L = _linhas(h)
    k = next((i for i, l in enumerate(L) if l == "Detalhes do imóvel"), None)
    if k is None:
        return None
    F = L[k:k + 80]
    fin = _depois(F, "Finalidade")
    tipo = tipo_imovel(_depois(F, "Tipo"))
    bairro = _bairro_rio(_depois(F, "Bairro"))
    if not tipo or not bairro or sem_acento(_depois(F, "Cidade")) != "rio de janeiro":
        return None
    venda = fin.lower().startswith("venda")
    i0 = next((i for i, l in enumerate(L[:k]) if l in ("À venda", "Para alugar", "Aluguel", "Locação")), None)
    preco = next((_brl(l) for l in L[i0:k] if l.startswith("R$")), 0.0) if i0 is not None else 0.0
    if not preco:
        return None
    ld = next((g for g in _ld(h) if g.get("@type") == "RealEstateListing"), {})
    m2 = lambda s: num(re.sub(r"[^\d,]", "", s).replace(",", ".")) if s else 0.0
    geo = re.search(r'"latitude":\s*(-2[23]\.\d+)\s*,\s*"longitude":\s*(-4[23]\.\d+)', h)
    cod = url.rsplit("-", 1)[-1]
    it = _item_rio("Lopes Enjoy", cod, url, venda, preco, tipo=tipo, bairro=bairro,
                   condominio=_brl(_depois(F, "Condomínio")), iptu=round(_brl(_depois(F, "IPTU/mês"))),
                   area=m2(_depois(F, "Área útil")) or m2(_depois(F, "Área total")),
                   quartos=int(num(_depois(F, "Quartos"))), banheiros=int(num(_depois(F, "Banheiros"))),
                   vagas=int(num(_depois(F, "Vagas"))), fotos=(ld.get("image") or [])[:MAX_FOTOS],
                   titulo=html.unescape(ld.get("name") or ""), descricao=html.unescape(ld.get("description") or ""))
    if geo:
        it["lat"], it["lng"] = float(geo.group(1)), float(geo.group(2))
    return it

def paiva_item(h, url):
    import html
    L = _linhas(h)
    i0 = neg = None
    for i, l in enumerate(L[:-1]):   # "R$ 390.000,00" "/VENDA" (ou "/" "VENDA")
        m = re.fullmatch(r"/\s*(VENDA|ALUGUEL|LOCAÇÃO)", (L[i + 1] + (L[i + 2] if L[i + 1] == "/" and i + 2 < len(L) else "")).upper())
        if re.fullmatch(r"R\$ [\d.,]+", l) and m:
            i0, neg = i, m.group(1); break
    if i0 is None or not _brl(L[i0]):
        return None
    preco, venda = _brl(L[i0]), neg == "VENDA"
    cidade = bairro = None
    for l in L[:i0]:   # "Ed. dos Bancários - Ingá - Niterói/RJ"
        m = re.search(r"([^-]+) - (Niterói|Rio de Janeiro)/RJ$", l)
        if m:
            b = _bairro_niteroi(m.group(1)) if m.group(2) == "Niterói" else _bairro_rio(m.group(1))
            if b: cidade, bairro = m.group(2), b; break
    titulo_pag = re.search(r"<title>([^<]*)", h)
    tipo = tipo_imovel(re.sub(r"/imovel/([a-z]+).*", r"\1", url.split(".br", 1)[-1]) + " " + (titulo_pag.group(1) if titulo_pag else ""))
    if not bairro or not tipo:
        return None
    rua = ""
    k = next((i for i, l in enumerate(L) if l == "Localização"), None)
    if k is not None and k + 1 < len(L):
        rua = re.split(r",| - ", L[k + 1])[0].strip()
    taxas = next((i for i, l in enumerate(L) if l == "Taxas"), len(L))
    T = L[taxas:taxas + 12]
    area = next((num(re.sub(r"[^\d,]", "", L[i + 1]).replace(",", ".")) for i, l in enumerate(L[:i0 + 40]) if l.startswith("Área") and i + 1 < len(L) and "m²" in L[i + 1]), 0.0)
    ld = next((g for g in _ld(h) if g.get("@type") == "RealEstateListing"), {})
    cod = url.rstrip("/").rsplit("/", 1)[-1]
    return _item_rio("Paiva Soluções", cod, url, venda, preco, tipo=tipo, bairro=bairro, cidade=cidade, endereco=rua,
                     condominio=_brl(_depois(T, "Condomínio")), iptu=round(_brl(_depois(T, "IPTU Mensal"))), area=area,
                     quartos=_conta(L, "Dormitório"), banheiros=_conta(L, "Banheiro"), vagas=_conta(L, "Vaga"),
                     fotos=(ld.get("image") or [])[:MAX_FOTOS], titulo=html.unescape(ld.get("name") or ""),
                     descricao=html.unescape(ld.get("description") or ""))

def miguez_cartoes(h):
    """Cartões de uma página de busca da Miguez: (total da busca, {url: item})."""
    import html
    tot = re.search(r"Foram encontrados.{0,120}?(\d+)", re.sub(r"<[^>]+>", " ", h), re.S)
    itens = {}
    for c in re.split(r'<div[^>]+class="[^"]*\bLI_Imovel\b', h)[1:]:
        url = re.search(r'href="(https://miguezimobiliaria\.com\.br/[a-z0-9-]+)"', c)
        if not url:
            continue
        foto = re.search(r'<img[^>]+src="(https://img\.apresenta\.me/[^"]+)"', c)
        L = _linhas(c)
        def antes(rot):   # "R$" "210.000" "Valor de Venda"
            for i in range(2, len(L)):
                if L[i] == rot and L[i - 2] == "R$": return _brl(L[i - 1])
            return 0.0
        venda = antes("Valor de Venda")
        aluguel = antes("Preço de Aluguel (Mensal)") or antes("Valor de Locação") or antes("Valor de Aluguel")
        cep = next((i for i, l in enumerate(L) if l.startswith("CEP:")), None)
        if cep is None or not (venda or aluguel):
            continue
        partes = [l for l in L[cep + 1:cep + 16] if l != ","]
        if len(partes) > 2 and partes[1] == "N°:": del partes[1:3]   # "Rua Aguiar" "N°:" "43"
        rua, bairro_l, cidade = (partes + ["", "", ""])[:3]
        bairro = _bairro_rio(bairro_l)
        tipo = tipo_imovel(next((L[i + 1] for i, l in enumerate(L[:-1]) if l == "»"), ""))
        if not bairro or not tipo or sem_acento(cidade) != "rio de janeiro":
            continue
        def antes_de(rot):   # "2" "Dormitório(s)"
            for i in range(1, len(L)):
                if L[i].startswith(rot) and re.fullmatch(r"\d+", L[i - 1]): return int(L[i - 1])
            return 0
        area = next((num(re.sub(r"[^\d,]", "", L[i + 1]).replace(",", ".")) for i, l in enumerate(L[:-1]) if l in ("Útil:", "Privativa:")), 0.0) \
            or next((num(re.sub(r"[^\d,]", "", L[i + 1]).replace(",", ".")) for i, l in enumerate(L[:-1]) if l == "Total:"), 0.0)
        wz = next((i for i, l in enumerate(L) if l == "Conversar por WhatsApp"), None)
        titulo = L[wz + 1] if wz is not None and wz + 1 < len(L) else ""
        u = url.group(1)
        it = _item_rio("Miguez", u.rsplit("/", 1)[-1], u, bool(venda), venda or aluguel, tipo=tipo, bairro=bairro,
                       endereco=rua, condominio=antes("Condomínio"), iptu=round(antes("IPTU")), area=area,
                       quartos=antes_de("Dormitório"), banheiros=antes_de("Banheiro"), vagas=antes_de("Vaga"),
                       fotos=[foto.group(1)] if foto else [], titulo=html.unescape(titulo))
        itens[u] = it
    return (int(tot.group(1)) if tot else len(itens)), itens

MIGUEZ_FOTOS_POR_RODADA = 150

def miguez_fotos(url):
    """Galeria da página do imóvel (a lista de busca só traz a capa)."""
    h = _get_pc(url)
    return list(dict.fromkeys(re.findall(r'<a href="(https://img\.apresenta\.me/[^"]+)" thumb=', h)))[:MAX_FOTOS]

def miguez_ler(guardado=None):
    base = PC_SITES["Miguez"]
    locs = re.findall(r"<loc>\s*(.*?)\s*</loc>", _get_pc(base + "/sitemap/locations.xml"))
    buscas = sorted({(m.group(1), m.group(2)) for m in (re.search(r"/imoveis/(venda|aluguel)/[a-z-]+/rio-de-janeiro/bairro-([a-z-]+)$", u) for u in locs)
                     if m and m.group(2) in NOMES_BAIRRO})   # só bairros que o site conhece (bairro desconhecido = busca sem filtro)
    achados = {}
    def faixa(neg, slug, a, b):
        _pausa()
        n, itens = miguez_cartoes(_get_pc(f"{base}/imoveis/{neg}/rio-de-janeiro/bairro-{slug}?valor[MIN]={a}&valor[MAX]={b}&order=valor_menor"))
        if n > len(itens) and n > 18 and b - a > 1000:   # não coube numa página: divide a faixa
            m = (a + b) // 2
            faixa(neg, slug, a, m); faixa(neg, slug, m + 1, b)
        else:
            achados.update(itens)
    for neg, slug in buscas:
        faixa(neg, slug, 0, VENDA_MAX if neg == "venda" else PC_ALUGUEL_MAX)
    # fotos: as já lidas vêm do guardado; as que faltam, da página do imóvel (no máximo MIGUEZ_FOTOS_POR_RODADA por rodada)
    velho = {u: g.get("it") or {} for u, g in (guardado or {}).items() if g.get("site") == "Miguez"}
    lidas = 0
    for u, it in achados.items():
        old = velho.get(u) or {}
        if len(old.get("fotos") or []) > len(it.get("fotos") or []):
            it["fotos"] = old["fotos"]
        if old.get("fotos_ok"):
            it["fotos_ok"] = True
        if len(it.get("fotos") or []) < 2 and not it.get("fotos_ok") and lidas < MIGUEZ_FOTOS_POR_RODADA:
            lidas += 1
            try:
                _pausa()
                f = miguez_fotos(u)
                if len(f) > len(it.get("fotos") or []):
                    it["fotos"] = f
                it["fotos_ok"] = True
            except Exception:
                pass
    log(f"Miguez: {lidas} galerias de fotos lidas")
    return achados

def maisveloz_fotos(cod):
    """Todas as fotos do imóvel. O site novo (React) só põe a capa no HTML e busca o resto em /public/, que o robots.txt
    dele fecha; o site antigo da MaisVeloz (maisvelozimoveis.com, plataforma Midas, aberto a robôs) mostra todas."""
    h = _get_pc(f"http://www.maisvelozimoveis.com/acessarlink/?codigo={cod}")
    achadas = re.findall(r'https://[^"\'\s>]+?/imoveis/fotos/(\d+)/img/(\d+_G\d+)\.jpg', h)
    if not achadas:
        return []
    from collections import Counter
    imv = Counter(a for a, _ in achadas).most_common(1)[0][0]   # o imóvel da página (há outros nos "semelhantes")
    base = re.search(r'(https://[^"\'\s>]+?/imoveis/fotos/)%s/img/' % imv, h).group(1)
    return [f"{base}{imv}/img/{n}.jpg" for n in dict.fromkeys(n for a, n in achadas if a == imv)][:MAX_FOTOS]

def maisveloz_ler(guardado):
    base = PC_SITES["MaisVeloz"]
    achados = {}
    velho = {u: g.get("it") for u, g in guardado.items() if g.get("site") == "MaisVeloz" and g.get("it")}
    n_fotos = [0]   # páginas de fotos lidas nesta rodada (no máximo 150; o resto na próxima)
    for slug, bairro in NOMES_BAIRRO.items():
        p = 1
        while True:
            try:
                h = _get_pc(f"{base}/imoveis/regioes/rj/rio-de-janeiro/{slug}" + (f"?page={p}" if p > 1 else ""))
            except urllib.error.HTTPError as e:
                if e.code == 404:   # bairro que o site não tem (a lista de bairros cresceu em 17/12/2026)
                    break
                raise
            cards = re.split(r'<a[^>]+href="/property/', h)[1:]
            for c in cards:
                cod = re.match(r"([A-Z0-9]+)", c).group(1)
                L = _linhas("<x>" + c.split("</a>", 1)[0])
                tq = next((l for l in L if re.search(r"quartos?|m²", l)), "")
                preco = next((_brl(l) for l in L if l.startswith("R$")), 0.0)
                tipo = tipo_imovel(next((l.split(" em ")[0] for l in L if " em " in l), ""))
                if not preco or not tipo or preco > VENDA_MAX or not any(_bairro_rio(l.split(",")[0]) == bairro for l in L):
                    continue
                q = re.search(r"(\d+) quartos?", tq); a = re.search(r"([\d.,]+) m²", tq)
                url = f"{base}/property/{cod}"
                old = velho.get(url) or {}
                if not old.get("descricao") and not old.get("sem_det"):
                    try:   # rua, texto e foto: a página do imóvel, lida uma vez
                        _pausa()
                        d = _get_pc(url)
                        desc = re.search(r'name="description" content="([^"]*)"', d)
                        foto = re.search(r'og:image" content="([^"]+)"', d)
                        import html
                        txt = html.unescape(desc.group(1)) if desc else ""
                        partes = txt.split("•", 1)[-1].strip().split(". ", 1)
                        old = {"endereco": partes[0].split(",")[0].strip() if partes else "", "descricao": partes[1] if len(partes) > 1 else txt,
                               "fotos": [foto.group(1)] if foto else [], "sem_det": not txt}
                    except Exception:
                        old = {}
                if len(old.get("fotos") or []) < 2 and not old.get("fotos_ok") and n_fotos[0] < 150:   # só a capa: busca as outras uma vez
                    n_fotos[0] += 1
                    try:
                        _pausa()
                        f = maisveloz_fotos(cod)
                        old = dict(old, fotos=f if len(f) > len(old.get("fotos") or []) else old.get("fotos") or [], fotos_ok=True)
                    except Exception:
                        pass
                it = _item_rio("MaisVeloz", cod, url, True, preco, tipo=tipo, bairro=bairro, endereco=old.get("endereco", ""),
                               area=num((a.group(1) if a else "0").replace(".", "").replace(",", ".")), quartos=int(q.group(1)) if q else 0,
                               fotos=old.get("fotos", []), descricao=old.get("descricao", ""), titulo=f"{tipo} em {bairro}")
                if old.get("sem_det"): it["sem_det"] = True
                if old.get("fotos_ok"): it["fotos_ok"] = True
                achados[url] = it
            prox = re.search(r'href="/imoveis/regioes/rj/rio-de-janeiro/%s\?page=%d"' % (slug, p + 1), h)
            if not cards or not prox:
                break
            p += 1
            _pausa()
        _pausa()
    return achados

def atualizar_pc_outras(guardado, tudo=False, so=None):
    """Roda no PC junto com o Midas. Devolve os sites que falharam (o que já havia deles fica como estava)."""
    falhas = []
    def por_busca(nome, ler):
        try:
            achados = ler()
            if not achados:
                raise RuntimeError("busca vazia")
            _pc_lista(guardado, nome, achados)
            log(f"{nome}: {len(achados)} imóveis")
        except Exception as e:
            falhas.append(nome); log(f"{nome}: falhou {repr(e)[:150]}")
    def por_pagina(nome, sitemap, filtro, parser, limite=None):
        try:
            xml = _get_pc(sitemap)
            urls = {}
            for loc, mod in re.findall(r"<loc>\s*([^<]*)\s*</loc>\s*(?:<lastmod>\s*([^<]*)\s*</lastmod>)?", xml):
                if not filtro(loc): continue
                urls[loc] = 1
                g = guardado.get(loc)
                if g and g.get("t") and mod and mod[:19] > g["t"][:19]:
                    g["t"] = ""
            _, novo, lidas, erro = _ler_site_rio(nome, urls, parser, guardado, tudo, True, get=_get_pc, rever_h=24 * 7, limite=limite)
            for u in [u for u, g in guardado.items() if g.get("site") == nome and u not in urls]:
                del guardado[u]
            guardado.update(novo)
            if erro: falhas.append(nome)
            do_site = [g for g in guardado.values() if g["site"] == nome]
            log(f"{nome}: {lidas} páginas lidas, {sum(1 for g in do_site if g.get('it'))} imóveis, {sum(1 for g in do_site if not g.get('t'))} na fila")
        except Exception as e:
            falhas.append(nome); log(f"{nome}: falhou {repr(e)[:150]}")
    bairros_re = "|".join(NOMES_BAIRRO)
    quer = lambda n: not so or n in so
    if quer("Attria"):   # portal de imobiliárias pequenas de Niterói e do Rio; recusa o GitHub (403), abre do PC
        try:
            n_at, f_at = atualizar_attria(guardado)
            if f_at: falhas.append("Attria")
        except Exception as e:
            falhas.append("Attria"); log(f"Attria: falhou {repr(e)[:150]}")
    if quer("CEMA"): por_busca("CEMA", cema_ler)
    if quer("Miguez"): por_busca("Miguez", lambda: miguez_ler(guardado))
    if quer("MaisVeloz"): por_busca("MaisVeloz", lambda: maisveloz_ler(guardado))
    if quer("Lopes Enjoy"):
        por_pagina("Lopes Enjoy", PC_SITES["Lopes Enjoy"] + "/sitemap.xml",
                   lambda u: re.search(r"/imoveis/(venda|locacao|aluguel)-(apartamento|cobertura|casa|kitnet|studio|loft|flat)[a-z-]*?-(%s)-" % bairros_re, u)
                   and "barra-da-tijuca" not in u, enjoy_item, limite=400)   # 120 páginas levavam 2 min; com o limite de 1 h dá para esvaziar a fila (1.200) em 3 rodadas
    if quer("Paiva Soluções"):
        por_pagina("Paiva Soluções", PC_SITES["Paiva Soluções"] + "/sitemap.xml", lambda u: "/imovel/" in u, paiva_item)
    return falhas

def itens_imob_rio(venda):
    """Anúncios guardados (aluguel ou venda), com a localização preenchida."""
    cache = carregar(GEOCACHE, {})
    itens, novas = [], 0
    guardado = carregar(IMOBRIO, {})
    guardado.update({u: g for u, g in carregar(IMOBPC, {}).items() if isinstance(g, dict)})   # lidas no PC (Midas)
    inicio = {}
    for g in guardado.values():
        inicio[g["site"]] = min(inicio.get(g["site"], g["d"]), g["d"])
    for g in guardado.values():
        it = g.get("it")
        if not it:
            continue
        it = dict(it)
        if (it.get("neg") == "venda") != venda:
            continue
        if g["site"] == "Attria" and it.get("criado"):   # anúncio velho no portal: provavelmente esquecido no ar
            try:
                if agora() - datetime.fromisoformat(it["criado"]) > timedelta(days=ATTRIA_IDADE_MAX["venda" if venda else "aluguel"]):
                    continue
            except ValueError:
                pass
        # sem data de publicação, o que veio na primeira carga do site não conta como "novo"
        if not it.get("criado") and datetime.fromisoformat(g["d"]) - datetime.fromisoformat(inicio[g["site"]]) < timedelta(hours=48):
            it["inicial"] = True
        if sem_acento(it.get("cidade")) == "rio de janeiro" and sem_acento(it.get("bairro")) not in AREA_NOMES:
            continue
        centro = geocodificar(it["bairro"], it["cidade"], cache)
        perto = lambda p: p and centro and abs(p[0] - centro[0]) < 0.025 and abs(p[1] - centro[1]) < 0.025
        if it.get("lat") is not None and not perto((it["lat"], it["lng"])):
            it["lat"] = it["lng"] = None   # coordenada de cadastro errada
        if it.get("lat") is None:
            ponto, rua = None, it.get("endereco")
            if rua:
                onde = f"{rua}, {it['bairro']}"
                chave = f"{sem_acento(onde)}|{sem_acento(it['cidade'])}"
                if chave not in cache and novas < 400:
                    novas += 1
                    geocodificar(onde, it["cidade"], cache)
                if perto(cache.get(chave)):
                    ponto, escala = cache[chave], 0.0006
            if not ponto and centro:
                ponto, escala = centro, 0.0018
            if ponto:
                dy, dx = _jitter(it["id"], escala)
                it["lat"], it["lng"], it["aprox"] = ponto[0] + dy, ponto[1] + dx, True
        site = SITES_RIO.get(it["anunciante"])
        if site:
            it["zap"], it["tel"] = contato_do_site(site)
        itens.append(it)
    salvar(GEOCACHE, cache)
    return itens

def venda_imob_rio():
    L = [_como_venda(it, it["preco"], "imobv-") for it in itens_imob_rio(True)]
    return [it for it in L if it["preco"] <= VENDA_MAX]

def atualizar_venda_imob_rio(t):
    """Leva a venda dessas imobiliárias para o arquivo de venda assim que é lida (sem esperar a parte da vez)."""
    venda = {k: v for k, v in carregar(VENDA, {}).items() if isinstance(v, dict)}
    nomes = set(SITES_RIO) | {"Attria"} | set(MIDAS_SITES) | set(PC_SITES)
    antigos = {k: v for k, v in venda.items() if v.get("fonte") == "Imobiliárias" and v.get("anunciante") in nomes}
    for k in antigos:
        del venda[k]
    for it in venda_imob_rio():
        a = antigos.get(it["id"]) or {}
        it["primeiro"] = a.get("primeiro") or it.get("criado") or iso(t)
        it["lido"] = iso(t)
        if a.get("preco") and a["preco"] != it["preco"]:
            it["preco_anterior"] = a["preco"]
        elif a.get("preco_anterior"):
            it["preco_anterior"] = a["preco_anterior"]
        venda[it["id"]] = it
    salvar(VENDA, venda)
    log(f"Imobiliárias Rio venda: {sum(1 for v in venda.values() if v.get('fonte') == 'Imobiliárias' and v.get('anunciante') in nomes)} anúncios")

# ---------------- Loft (marketplace; volume pequeno no RJ) ----------------
LOFT = "https://loft.com.br"
LOFT_HORAS = 3
LOFT_BUSCAS = [(t, c, nome) for t in ("apartamentos", "casas")
               for c, nome in (("rj/rio-de-janeiro", "Rio de Janeiro"), ("rj/niteroi", "Niterói"))]

def loft_pagina(url):
    h = _get_html(url)
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', h, re.S)
    if not m:
        return [], 0
    for q in json.loads(m.group(1))["props"]["pageProps"]["dehydratedState"]["queries"]:
        if q["queryKey"] and q["queryKey"][0] == "Listing:Search":
            d = q["state"].get("data") or {}
            return [x.get("listing") or {} for x in d.get("listings") or []], (d.get("pagination") or {}).get("totalPages") or 0
    return [], 0

def loft_item(L, cidade):
    if L.get("transactionType") != "FOR_RENT" or (L.get("rentalPeriod") or "MONTHLY") != "MONTHLY":
        return None
    aluguel = num(L.get("rentalPrice"))
    tipo = {"apartment": "Apartamento", "house": "Casa"}.get(L.get("homeType")) or tipo_imovel(L.get("propertyType") or "")
    if not aluguel or not tipo:
        return None
    a = L.get("address") or {}
    geo = L.get("_geoloc") or {}
    condo = num(L.get("complexFee"))
    return {
        "id": f"loft-{L['id']}", "fonte": "Loft", "tipo": tipo, "anunciante": L.get("agencyName") or "",
        "url": f"{LOFT}/imovel/{'casa' if tipo == 'Casa' else 'apartamento'}/{L['id']}?tipoTransacao=aluguel",
        "lat": num(geo.get("lat")) or num(a.get("lat")) or None, "lng": num(geo.get("lng")) or num(a.get("lng")) or None,
        "aprox": not a.get("number"),
        "aluguel": aluguel, "condominio": condo, "iptu": round(num(L.get("propertyTax"))),
        "total": aluguel + condo, "area": num(L.get("area")), "quartos": int(num(L.get("bedrooms"))),
        "banheiros": int(num(L.get("restrooms"))), "vagas": int(num(L.get("parkingSpots"))),
        "bairro": a.get("neighborhood") or "", "cidade": cidade,
        "endereco": " ".join(str(p) for p in (a.get("streetName"), a.get("number")) if p),
        "fotos": [f"https://content.loft.com.br/homes/{L['id']}/mobile_{f}" for f in L.get("photos") or []][:MAX_FOTOS],
        "titulo": "", "descricao": (L.get("description") or "").strip(), "criado": L.get("createdAt"),
        "mobiliado": "FURNISHED" in (L.get("unitFeatures") or []),
    }

def coletar_loft():
    # o servidor da Loft (desde 14/11/2026) devolve ao acaso páginas de outra cidade (Guarulhos, SP...)
    # ou "não encontrado": cada página é pedida de novo até vir da cidade certa
    itens, paginas, falhas = {}, 0, []
    for tipo, cid, nome in LOFT_BUSCAS:
        pag, total = 1, 1
        while pag <= max(total, 1) and pag <= 30:
            lst, ok = [], False
            for tentativa in range(6):
                try:
                    l, t = loft_pagina(f"{LOFT}/aluguel/{tipo}/{cid}" + (f"?pagina={pag}" if pag > 1 else ""))
                except Exception:
                    l, t = None, 0
                paginas += 1
                if l is not None and all(sem_acento((L.get("address") or {}).get("city")) == sem_acento(nome) for L in l):
                    lst, ok = l, True
                    if pag == 1:
                        total = t
                    break
                time.sleep(random.uniform(1.0, 2.5))
            if not ok:
                falhas.append(f"{tipo}/{cid} p{pag}")
            for L in lst:
                it = loft_item(L, nome)
                if it:
                    itens[it["id"]] = it
            if ok and not lst:
                break
            pag += 1
            time.sleep(random.uniform(1.0, 2.0))
    log(f"Loft: {paginas} páginas, {len(itens)} anúncios" + (f"; falharam: {falhas}" if falhas else ""))
    if not itens and falhas:
        raise RuntimeError("Loft: nenhuma busca respondeu")
    return list(itens.values())

# ---------------- consolidação ----------------
def passa_filtro(it):
    # sem metragem informada não é motivo para tirar: só sai quem declara área abaixo do mínimo
    # locação por temporada/diária não é aluguel mensal (o preço é por dia/semana)
    if re.search(r"temporada|di[aá]ria|por noite|airbnb", sem_acento(it.get("titulo") or "")):
        return False
    return (0 < it["total"] <= TOTAL_MAX and (not it["area"] or it["area"] >= AREA_MIN)
            and sem_acento(it.get("cidade")) in CIDADES_OK)

SUMIDOS = DADOS / "sumidos.json"   # anúncios que saíram do ar (para reconhecer quando voltam com outro id)

def _assinatura(v):
    """Mesmo imóvel re-anunciado: mesma fonte, tipo, quartos, área, condomínio e bairro."""
    if not v.get("area") or not v.get("quartos"):
        return None
    return "|".join([v["fonte"], v.get("tipo") or "", str(v["quartos"]), str(round(v["area"])),
                     str(round((v.get("condominio") or 0) / 10)), sem_acento(v.get("bairro") or "")])

def _mesmo_imovel(a, b):
    if abs((a.get("aluguel") or 0) - (b.get("aluguel") or 0)) > 0.12 * max(a.get("aluguel") or 1, 1):
        return False
    if a.get("lat") and b.get("lat") and not a.get("aprox") and not b.get("aprox"):
        if abs(a["lat"] - b["lat"]) > 0.0015 or abs(a["lng"] - b["lng"]) > 0.0015:
            return False
    return True

def registrar_sumidos(estado_antes, estado, t):
    sum_ = carregar(SUMIDOS, {})
    for k, v in estado_antes.items():
        if k not in estado:
            sum_[k] = {c: v.get(c) for c in ("fonte", "tipo", "quartos", "area", "condominio", "aluguel", "bairro",
                                              "lat", "lng", "aprox", "primeiro", "antes")}
            sum_[k]["sumiu"] = iso(t)
    lim = t - timedelta(days=90)
    sum_ = {k: v for k, v in sum_.items() if datetime.fromisoformat(v["sumiu"]) > lim}
    salvar(SUMIDOS, sum_)
    return sum_

# ---------------- sumiu da busca não é saiu do ar: reverificação dos links ----------------
# Um anúncio que a busca deixa de mostrar (limite de páginas, filtro, instabilidade) muitas vezes segue aberto.
# Em vez de apagar, a coleta marca "ausente" e confere o link (a API do VivaReal, a página do QuintoAndar, a página do
# anúncio nos demais): no ar → continua na lista; fora do ar → vai para fora.json com fotos e dados, e a página mostra
# esmaecido. Sem como conferir (OLX, Imovelweb, Loft: bloqueiam robôs) → sai como antes. Bloqueio nunca é contornado:
# erro 403/429 ou rede = "não deu para saber", a conferência desse site para na rodada.
FORA = DADOS / "fora.json"
FORA_DIAS = 30            # quanto tempo o anúncio fora do ar fica guardado
CONF_HORAS = 24           # confirmado no ar: só se confere de novo depois disso
VERIF_POR_RODADA = 250    # conferências por rodada (o resto espera a próxima)
INCERTO_DIAS = 3          # sem conseguir confirmar por tanto tempo: vai para "fora do ar" como não confirmado
GENERICO_DIAS = 7         # sites sem conferência segura (só a página): no máximo tantos dias sem aparecer na busca
VERIFICAVEIS = ("QuintoAndar", "VivaReal", "Chaves na Mão", "Imobiliárias")
_MARCAS_FORA = ("imovel indisponivel", "anuncio indisponivel", "imovel nao encontrado", "anuncio nao encontrado", "nao esta mais disponivel",
                "pagina nao encontrada", "imovel nao esta disponivel", "ja foi vendido", "ja foi alugado", "anuncio expirado",
                "anuncio removido", "oferta encerrada", "imovel vendido", "imovel alugado")

def _checar_link(it):
    """"vivo", "fora" ou None (não deu para saber: bloqueio, erro de rede, página que não entendi)."""
    fonte, venda = it.get("fonte"), it.get("neg") == "venda"
    iid = str(it.get("id") or "").split("-", 1)[-1]
    try:
        if fonte == "VivaReal":   # a mesma API da busca, filtrando pelo código do anúncio
            p = {"business": "SALE" if venda else "RENTAL", "listingType": "USED", "addressState": "Rio de Janeiro", "addressCountry": "Brasil",
                 "size": "1", "from": "0", "includeFields": "search(totalCount)", "categoryPage": "RESULT", "id": iid}
            d = http_json(VR_URL + "?" + urllib.parse.urlencode(p), VR_HDR, tentativas=2)["search"]
            return "vivo" if d.get("totalCount") else "fora"
        if fonte == "QuintoAndar":   # a página traz o estado do imóvel: "publicado" = no ar
            h = _get_html(f"https://www.quintoandar.com.br/imovel/{iid}/" + ("comprar" if venda else "alugar"))
            m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', h, re.S)
            if not m:
                return None
            hi = json.loads(m.group(1))["props"]["pageProps"]["initialState"]["house"]["houseInfo"]
            return "vivo" if str(hi.get("id") or "") == iid and hi.get("status") in ("publicado", "published") else "fora"
        url = it.get("url") or ""   # Chaves na Mão, imobiliárias: a própria página do anúncio
        if not url:
            return None
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "pt-BR,pt;q=0.9"})
        with urllib.request.urlopen(req, timeout=30) as r:
            final, h = r.geturl(), r.read(900_000).decode("utf-8", "replace")
        cod = str(it.get("id") or "").split("-", 2)[-1].lower()
        if len(cod) >= 4 and cod in url.lower() and cod not in final.lower():   # mandou para a lista ou a página inicial
            return "fora"
        vis = re.sub(r"<(script|style)\b.*?</\1>", " ", h, flags=re.S | re.I)
        vis = sem_acento(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", vis))).lower()[:4000]
        return "fora" if any(m in vis for m in _MARCAS_FORA) else "vivo"
    except urllib.error.HTTPError as e:
        return "fora" if e.code in (404, 410) else None
    except Exception:
        return None

def _vale_guardar(v, perim):
    """Só vale conferir e guardar o que a página mostraria (dentro da área e dos filtros)."""
    if v.get("neg") == "venda":
        return bool(v.get("preco")) and sem_acento(v.get("cidade")) in CIDADES_OK and na_area(v, perim)
    return passa_filtro(v) and na_area(v, perim)

def reverificar_ausentes(estado, venda, t, perim=None, limite=None):
    """Confere o link dos anúncios que a busca deixou de mostrar. Devolve um resumo para o log."""
    perim = perim if perim is not None else ler_perimetro()
    fora = carregar(FORA, {})
    cand = []
    for d in (estado, venda):
        for k, v in list(d.items()):
            if not isinstance(v, dict) or not v.get("ausente"):
                continue
            if v.get("fonte") not in VERIFICAVEIS or not _vale_guardar(v, perim):
                del d[k]; continue   # sem como conferir, ou fora da área: sai como antes
            cand.append((d, k, v))
    cand.sort(key=lambda c: c[2].get("verif") or "")   # nunca conferidos primeiro
    cont = {"vivo": 0, "fora": 0, "incerto": 0, "pulado": 0}
    seguidas, parado = {}, set()
    feitos = 0
    for d, k, v in cand:
        f = v["fonte"]
        dias_aus = (t - datetime.fromisoformat(v["ausente"])).total_seconds() / 86400
        conf = v.get("conf")
        if conf and (t - datetime.fromisoformat(conf)).total_seconds() < CONF_HORAS * 3600 and not (f in ("Chaves na Mão", "Imobiliárias") and dias_aus > GENERICO_DIAS):
            cont["pulado"] += 1; continue   # confirmado há pouco: segue no ar
        res = None
        if feitos < (limite or VERIF_POR_RODADA) and f not in parado:
            res = _checar_link(v); feitos += 1
            if res == "fora":   # o QuintoAndar já respondeu "fora" para anúncio no ar: só vale depois de 3 leituras iguais
                for espera in (2, 5):
                    time.sleep(espera)
                    res = _checar_link(v)
                    if res != "fora":
                        break
            v["verif"] = iso(t)   # só marca quem foi mesmo conferido (os que ficaram para a próxima rodada vêm primeiro)
            time.sleep(random.uniform(0.25, 0.6))
            seguidas[f] = seguidas.get(f, 0) + 1 if res is None else 0
            if seguidas[f] >= 5:
                parado.add(f); log(f"Reverificação: {f} não respondeu 5 vezes seguidas; paro por aqui nesta rodada")
        if res == "vivo":
            v["conf"] = iso(t); cont["vivo"] += 1
            if f in ("Chaves na Mão", "Imobiliárias") and dias_aus > GENERICO_DIAS:   # só a página diz que está no ar: não vale para sempre
                fora[k] = {"it": v, "fora": iso(t), "nv": "incerto"}; del d[k]; cont["fora"] += 1
            continue
        if res == "fora" or (res is None and not conf and dias_aus > INCERTO_DIAS):
            fora[k] = {"it": v, "fora": iso(t), "nv": "confirmado" if res == "fora" else "incerto"}
            del d[k]; cont["fora" if res == "fora" else "incerto"] += 1
    lim = t - timedelta(days=FORA_DIAS)
    presentes = set(estado) | set(venda)
    fora = {k: e for k, e in fora.items() if k not in presentes and datetime.fromisoformat(e["fora"]) > lim}
    for e in fora.values():   # guarda só o que a página usa; descrição e fotos limitadas
        it = e["it"]
        for c in ("ausente", "verif", "conf", "det", "sinais"):
            it.pop(c, None)
        if len(it.get("fotos") or []) > 8: it["fotos"] = it["fotos"][:8]
        if len(it.get("descricao") or "") > 1500: it["descricao"] = it["descricao"][:1500]
    salvar(FORA, fora)
    log(f"Reverificação de links: {feitos} conferidos ({cont['vivo']} no ar, {cont['fora']} fora do ar, {cont['incerto']} sem confirmar; "
        f"{cont['pulado']} já confirmados); {len(fora)} fora do ar guardados")
    return cont

def ligar_reanuncios(lista, estado, ativos):
    """Liga cada anúncio ativo aos ids antigos do mesmo imóvel (que saíram do ar ou expiraram),
    para o favorito/visto seguir o anúncio quando ele é republicado."""
    pool = {}
    for k, v in list(carregar(SUMIDOS, {}).items()) + [(k, v) for k, v in estado.items() if k not in ativos]:
        a = _assinatura(v)
        if a:
            pool.setdefault(a, []).append((k, v))
    n = 0
    for v in lista:
        a = _assinatura(v)
        if not a or a not in pool:
            continue
        antes = set()
        for k, o in pool[a]:
            if k != v["id"] and _mesmo_imovel(v, o) and (o.get("primeiro") or "") <= (v.get("primeiro") or "9"):
                antes.add(k)
                antes.update(o.get("antes") or [])
        antes.discard(v["id"])
        if antes:
            v["antes"] = sorted(antes)
            n += 1
    log(f"Re-anúncios reconhecidos: {n}")

def mesclar(estado, itens, t, fonte_completa=None):
    """Atualiza o estado. Se fonte_completa, marca como removidos os que não vieram."""
    vistos = set()
    fontes_com_historico = {v["fonte"] for v in estado.values()}
    for it in itens:
        if not passa_filtro(it):
            continue
        vistos.add(it["id"])
        antigo = estado.get(it["id"])
        if antigo and antigo.get("det") and not it.get("det"):
            for k in ("lat", "lng", "endereco", "descricao"):
                if antigo.get(k):
                    it[k] = antigo[k]
            if len(antigo.get("fotos") or []) > len(it.get("fotos") or []):
                it["fotos"] = antigo["fotos"]
            it["det"] = True
        if antigo:
            it["primeiro"] = antigo["primeiro"]
            if antigo.get("inicial"):
                it["inicial"] = True
        else:
            it["primeiro"] = iso(t)
            # na primeira coleta de uma fonte tudo seria "novo"; marca como carga inicial
            if it["fonte"] not in fontes_com_historico:
                it["inicial"] = True
        if it.get("criado"):  # VivaReal informa a data de publicação
            try:
                c = datetime.fromisoformat(it["criado"])
                if c < datetime.fromisoformat(it["primeiro"]):
                    it["primeiro"] = iso(c)
                it.pop("inicial", None)
            except ValueError:
                pass
        it["visto"] = iso(t)
        if antigo and antigo.get("total") and antigo["total"] != it["total"]:
            it["total_anterior"] = antigo["total"]
        elif antigo and antigo.get("total_anterior"):
            it["total_anterior"] = antigo["total_anterior"]
        estado[it["id"]] = it
    if fonte_completa:
        for k in [k for k, v in estado.items() if v["fonte"] == fonte_completa and k not in vistos]:
            if fonte_completa in VERIFICAVEIS:   # a busca não mostrou: marca e deixa a reverificação dos links decidir
                estado[k].setdefault("ausente", iso(t))
            else:
                del estado[k]
    return len(vistos)

# ---------------- perímetro (lido da memória compartilhada no GitHub Gist) ----------------
CONFIG = BASE / "config.json"
PERIM_CACHE = DADOS / "perimetro.json"
PERIM_PADRAO = BASE / "perimetro_padrao.json"
# folga em volta do desenho (metros), pelo erro medido de cada fonte: comparando o mesmo imóvel
# anunciado com endereço exato num site e aproximado em outro, ~70% dos aproximados caem a até esta distância
MARGEM_EXATO = 60
MARGEM_APROX = {"Loft": 250, "VivaReal": 400, "Imobiliárias": 800, "OLX": 900, "Chaves na Mão": 900, "Imovelweb": 1000}
MARGEM_APROX_PADRAO = 800

FOLGA_M = 300   # entorno das áreas desenhadas que também entra no mapa (mesmo valor no index.html)

def margem_de(v):
    return MARGEM_APROX.get(v.get("fonte"), MARGEM_APROX_PADRAO) if v.get("aprox") else MARGEM_EXATO

PERIM_T = 0   # carimbo (ms) do perímetro usado na última geração do site

def ler_perimetro():
    cfg = carregar(CONFIG, {})
    pid = (cfg.get("firebase") or {}).get("projectId")
    if pid:  # perímetro público no Firestore (gravado pela página depois do login)
        try:
            d = http_json(f"https://firestore.googleapis.com/v1/projects/{pid}/databases/(default)/documents/publico/perimetro", tentativas=2)
            per = json.loads(d["fields"]["geojson"]["stringValue"])
            global PERIM_T
            PERIM_T = int((d["fields"].get("t") or {}).get("integerValue") or 0)
            if per and per.get("features"):
                salvar(PERIM_CACHE, per)
                return per
        except Exception as e:
            log("Perímetro: Firestore indisponível, tento o gist:", repr(e)[:120])
    gid = cfg.get("gist_id")
    if gid:
        try:
            g = http_json(f"https://api.github.com/gists/{gid}", {"Accept": "application/vnd.github+json"}, tentativas=2)
            mem = json.loads(g["files"]["memoria.json"]["content"])
            if mem.get("perimetro", {}).get("features"):
                salvar(PERIM_CACHE, mem["perimetro"])
                return mem["perimetro"]
        except Exception as e:
            log("Perímetro: não consegui ler o gist, uso o último salvo:", repr(e)[:120])
    return carregar(PERIM_CACHE, None) or carregar(PERIM_PADRAO, None)

def _dentro(lng, lat, anel):
    d = False
    j = len(anel) - 1
    for i in range(len(anel)):
        xi, yi = anel[i][0], anel[i][1]
        xj, yj = anel[j][0], anel[j][1]
        if (yi > lat) != (yj > lat) and lng < (xj - xi) * (lat - yi) / ((yj - yi) or 1e-12) + xi:
            d = not d
        j = i
    return d

def _dist_seg(px, py, ax, ay, bx, by):
    dx, dy = bx - ax, by - ay
    t = max(0, min(1, ((px - ax) * dx + (py - ay) * dy) / ((dx * dx + dy * dy) or 1e-12)))
    return ((px - ax - t * dx) ** 2 + (py - ay - t * dy) ** 2) ** 0.5

def no_perimetro(lat, lng, perim, margem_m=400):
    if not perim or not perim.get("features"):
        return True
    import math
    kx = math.cos(math.radians(lat))  # distância em graus de latitude: corrige a longitude
    lim = margem_m / 111_000
    for f in perim["features"]:
        g = f.get("geometry") or {}
        polis = [g["coordinates"]] if g.get("type") == "Polygon" else g.get("coordinates", []) if g.get("type") == "MultiPolygon" else []
        for poli in polis:
            anel = poli[0]
            if _dentro(lng, lat, anel):
                return True
            if any(_dist_seg(lng * kx, lat, anel[i][0] * kx, anel[i][1], anel[i + 1][0] * kx, anel[i + 1][1]) < lim
                   for i in range(len(anel) - 1)):
                return True
    return False

PRIORIDADE = {"QuintoAndar": 0, "VivaReal": 1, "Chaves na Mão": 2, "Imobiliárias": 3, "Loft": 4, "Imovelweb": 5, "OLX": 6}
BAIRROS_PERIM = {sem_acento(b.replace("-", " ")) for bs in BAIRROS_BUSCA.values() for b in bs}

_CENTROS = None
def _centro_bairro(bairro, cidade):
    global _CENTROS
    if _CENTROS is None:
        _CENTROS = carregar(GEOCACHE, {})
    return _CENTROS.get(f"{sem_acento(bairro)}|{sem_acento(cidade)}")

def _cid(v):
    c = sem_acento(v.get("cidade"))
    return "niteroi" if c == "niteroi" else "rio-de-janeiro" if c == "rio de janeiro" else None

def no_escopo(v):
    """Bairro do anúncio está na lista escolhida (ESCOPO_BAIRROS). Se o anúncio tem coordenada exata a mais de
    3,5 km do centro do bairro, o nome do bairro provavelmente está errado e não vale."""
    cid = _cid(v)
    if not cid or _bkey(v.get("bairro")) not in ESCOPO_SET.get(cid, ()):
        return False
    if v.get("lat") is not None and not v.get("aprox"):
        c = _centro_bairro(v["bairro"], v.get("cidade"))
        if c and ((v["lat"] - c[0]) ** 2 + ((v["lng"] - c[1]) * 0.92) ** 2) ** 0.5 > 3.5 / 111:
            return False
    return True

def na_area(v, perim, margem=None):
    """Escopo do mapa: bairro escolhido OU dentro de alguma área desenhada (com a folga de cada fonte)."""
    if no_escopo(v):
        return True
    if v.get("lat") is None or v.get("lng") is None:
        return not v.get("bairro") or sem_acento(v["bairro"]) in BAIRROS_PERIM
    return no_perimetro(v["lat"], v["lng"], perim, max(margem_de(v), FOLGA_M) if margem is None else margem)

def retangulos_escopo(perim, meia=0.016):
    """Anéis (lng, lat) em volta do centro de cada bairro escolhido que não cai numa área desenhada,
    para fontes que buscam por retângulo (QuintoAndar venda)."""
    cache, aneis = carregar(GEOCACHE, {}), []
    for cid, l in ESCOPO_BAIRROS.items():
        for b in l:
            nome = (NOMES_BAIRRO if cid == "rio-de-janeiro" else NOMES_NITEROI).get(b) or b.replace("-", " ").title()
            c = geocodificar(nome, CIDADE_NOME[cid], cache)
            if not c or no_perimetro(c[0], c[1], perim, 0):
                continue
            la, ln = c
            aneis.append([[ln - meia, la - meia], [ln + meia, la - meia], [ln + meia, la + meia], [ln - meia, la + meia], [ln - meia, la - meia]])
    salvar(GEOCACHE, cache)
    return aneis

def _ts(txt):
    try:
        d = datetime.fromisoformat(str(txt).replace("Z", "+00:00"))
        return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()
    except ValueError:
        return 0

def _ts_versao(v):
    """Quando esta versão do anúncio entrou no ar (0 = não se sabe: já existia quando a coleta começou)."""
    if v.get("criado"):
        return _ts(v["criado"])
    return 0 if v.get("inicial") else _ts(v.get("primeiro"))

def _mais_recente_primeiro(lista):
    return sorted(lista, key=lambda v: (-_ts_versao(v), PRIORIDADE.get(v["fonte"], 9), v["id"]))

def _rua(v):
    return re.sub(r"[\d\W]+", "", sem_acento(v.get("endereco")))

def _numero(v):
    m = re.search(r"\b(\d{1,5})\s*$", v.get("endereco") or "")
    return m.group(1).lstrip("0") if m else ""

def _iptu_bate(a, b):
    """Iguais (com arredondamento); muita gente digita o IPTU mensal no campo anual, então x e 12x também conferem."""
    return abs(a - b) <= max(2, 0.15 * max(a, b)) or abs(a * 12 - b) <= 12 or abs(b * 12 - a) <= 12

def iptu_do_mes(v):
    """IPTU por mês, desfazendo a troca mês/ano que os anunciantes fazem (conferido em 10/12/2026 com o mesmo anúncio em
    sites diferentes): no VivaReal o campo é anual, mas ~95% digitam o valor do mês, então o valor dividido por 12 sai 12x
    menor; nos outros, alguns digitam o ano inteiro. O normal é de 1,5% a 15% do aluguel; na venda, de 0,1 a 0,7 por mil
    do preço (os dois erros formam um vale bem claro em 0,09 e 1 por mil)."""
    i, aluguel, preco = max(0, v.get("iptu") or 0), v.get("aluguel") or 0, v.get("preco") or 0
    if v.get("neg") == "venda" or (preco and not aluguel):
        if i and preco and v.get("fonte") == "VivaReal" and i / preco < 0.00009:
            return round(i * 12)
        if i and preco and v.get("fonte") not in ("VivaReal", "QuintoAndar") and i / preco > 0.001:
            return round(i / 12)
        return round(i)
    if not i or not aluguel:
        return i
    if v.get("fonte") == "VivaReal" and i / aluguel < 0.0165:
        return round(i * 12)
    if v.get("fonte") != "VivaReal" and i / aluguel > 0.20:
        return round(i / 12)
    return round(i)

def somar_iptu(lista):
    """Só para o que vai ao site e aos alertas: total = aluguel + condomínio + IPTU do mês. No estado guardado o total segue
    sem IPTU, para a detecção de preço que baixou não confundir IPTU informado depois com mudança de preço."""
    for v in lista:
        i = max(0, v.get("iptu") or 0)
        v["total"] = round((v.get("aluguel") or 0) + max(0, v.get("condominio") or 0) + i, 2)
        if v.get("total_anterior"):
            v["total_anterior"] = round(v["total_anterior"] + i, 2)

def _ruas_batem(a, b, numero=True):
    ra, rb = _rua(a), _rua(b)
    if ra and rb and ra not in rb and rb not in ra:
        return False
    na, nb = _numero(a), _numero(b)
    return not (numero and na and nb and na != nb)

def _perto(a, b, graus):
    return (a.get("lat") is not None and b.get("lat") is not None
            and abs(a["lat"] - b["lat"]) < graus and abs(a["lng"] - b["lng"]) < graus)

def _chaves_foto(v):
    saida = set()
    for u in v.get("fotos") or []:
        u = u.split("?")[0]
        saida.add(u.split("/vr-listing/")[1].split("/")[0] if "/vr-listing/" in u else u.rsplit("/", 1)[-1])
    return saida

def _texto_parecido(a, b):
    def trios(v):
        p = re.findall(r"[a-z0-9]+", sem_acento(v.get("descricao")))
        return {tuple(p[i:i + 3]) for i in range(len(p) - 2)}
    x, y = trios(a), trios(b)
    return min(len(x), len(y)) >= 12 and len(x & y) / min(len(x), len(y)) >= 0.8

def mesmo_anuncio(a, b, campo):
    """Mesmíssimo valor (aluguel ou preço), condomínio, IPTU e área = mesmo anúncio, desde que o resto não
    contradiga (tipo, lugar, rua, quartos). Vale também entre anúncios do mesmo site. Se o valor mudou, não junta."""
    if not (a.get(campo) and b.get(campo) and a.get("area") and b.get("area")):
        return False
    if round(a[campo]) != round(b[campo]) or abs(a["area"] - b["area"]) >= 1:
        return False
    if a.get("tipo") and b.get("tipo") and a["tipo"] != b["tipo"]:
        return False
    ac, bc = max(0, a.get("condominio") or 0), max(0, b.get("condominio") or 0)
    ai, bi = max(0, a.get("iptu") or 0), max(0, b.get("iptu") or 0)
    if abs(ac - bc) > 1:                      # condomínio igual (ou nenhum dos dois informa)
        return False
    # condomínio "quebrado" (ex.: 3.258) na mesma rua identifica o apartamento mesmo que cada site digite um IPTU
    digital = bool(ac % 50 and _rua(a) and _rua(b))
    if ai and bi and not digital and not _iptu_bate(ai, bi):   # IPTU parecido quando os dois informam
        return False
    ba, bb = sem_acento(a.get("bairro")), sem_acento(b.get("bairro"))
    if not ((ba and ba == bb) or _perto(a, b, 0.006)):
        return False
    if a.get("lat") is not None and b.get("lat") is not None and not a.get("aprox") and not b.get("aprox") and not _perto(a, b, 0.003):
        return False
    if not _ruas_batem(a, b, numero=not (ai and bi and _iptu_bate(ai, bi))):   # IPTU conferindo, nº divergente é erro de cadastro
        return False
    forte = bool(ac and ai and bi and _iptu_bate(ai, bi))            # condomínio e IPTU conferem: quartos/vagas divergentes são erro de cadastro
    qa, qb = a.get("quartos") or 0, b.get("quartos") or 0
    if qa and qb and abs(qa - qb) > (1 if forte else 0):
        return False
    va, vb = a.get("vagas") or 0, b.get("vagas") or 0
    if not forte and va and vb and va != vb:
        return False
    if ac:
        return True                           # valor, condomínio e área iguais
    # sem condomínio para comparar: precisa de mais um sinal (IPTU igual, mesma rua, mesmo título com os mesmos cômodos,
    # foto repetida ou descrição muito parecida)
    titulo = sem_acento(a.get("titulo"))
    mesmo_titulo = titulo and titulo == sem_acento(b.get("titulo")) and qa == qb and a.get("banheiros") == b.get("banheiros")
    return bool((ai and bi and abs(ai - bi) <= 2) or (_rua(a) and _rua(b)) or mesmo_titulo or (_chaves_foto(a) & _chaves_foto(b)) or _texto_parecido(a, b))

def _absorver(dono, v):
    """dono é a versão mais recente e é a que aparece; v vira um link em 'também em' e completa o que faltar."""
    links = dono.setdefault("tambem", [])
    if v["url"] != dono["url"] and len(links) < 8 and all(t["url"] != v["url"] for t in links):
        e = {"fonte": v["fonte"], "url": v["url"]}
        if v.get("anunciante"): e["quem"] = v["anunciante"]
        if v.get("em_breve"): e["breve"] = 1
        if v.get("criado"): e["pub"] = str(v["criado"])[:10]   # data de publicação naquele site (ex.: Attria)
        for k in ("zap", "tel"):              # o contato de cada cópia vai junto do link dela
            if v.get(k) and v.get(k) != dono.get(k): e[k] = v[k]
        # área e condomínio de cada cópia: o site avisa quando os anúncios do mesmo imóvel divergem
        if v.get("area"): e["area"] = round(v["area"], 1)
        if v.get("condominio") and v["condominio"] > 0: e["cond"] = round(v["condominio"])
        links.append(e)
    # a marcação (favorito, oculto, visto) feita em qualquer um dos anúncios vale para o conjunto
    dono["iguais"] = sorted(set(dono.get("iguais") or []) | {v["id"]} | set(v.get("antes") or []))
    # desde quando o imóvel está no ar (a data mostrada é a da versão mais recente)
    datas = (dono.get("desde"), dono.get("criado") or dono.get("primeiro"), v.get("criado") or v.get("primeiro"))
    d = min((x for x in datas if x and _ts(x)), key=_ts, default=None)
    if d: dono["desde"] = d
    if v.get("inicial") and not v.get("criado"): dono["velho"] = True
    if v.get("em_breve") and v["fonte"] != dono["fonte"]: dono["em_breve"] = True
    campos = ["condominio", "iptu", "quartos", "banheiros", "vagas", "endereco", "descricao", "video"]
    if dono.get("anunciante") and dono.get("anunciante") == v.get("anunciante"):
        campos += ["tel", "zap"]              # telefone de outra imobiliária não entra no anúncio desta
    if v.get("sinais"): dono["sinais"] = sorted(set(dono.get("sinais") or []) | set(v["sinais"]))
    for k in campos:
        atual = dono.get(k)
        if (not atual or (isinstance(atual, (int, float)) and atual < 0)) and v.get(k):
            dono[k] = v[k]
    if len(dono.get("fotos") or []) < 3 and len(v.get("fotos") or []) > len(dono.get("fotos") or []):
        dono["fotos"] = v["fotos"]
    if (dono.get("lat") is None or dono.get("aprox")) and v.get("lat") is not None and not v.get("aprox"):
        dono["lat"], dono["lng"], dono["aprox"] = v["lat"], v["lng"], False

def agrupar_repetidos(lista):
    """O mesmo apartamento costuma estar em vários sites e várias vezes no mesmo site. Junta (a) quem tem os mesmos
    aluguel, condomínio, IPTU e área (mesmo_anuncio) e (b), entre sites diferentes, mesmo aluguel, área ±1 m², quartos
    compatíveis e mesmo bairro ou ~600 m. Aparece a versão mais recente; as outras viram 'também em'."""
    baldes, saida = {}, []
    for v in _mais_recente_primeiro(lista):
        if not v.get("aluguel") or not v.get("area"):
            saida.append(v); continue
        cid, alug, area = sem_acento(v.get("cidade")), int(round(v["aluguel"])), int(round(v["area"]))
        dono = None
        for a in (area - 1, area, area + 1):
            for p in baldes.get((cid, alug, a), []):
                if mesmo_anuncio(p, v, "aluguel"):
                    dono = p; break
                if p["fonte"] == v["fonte"]:
                    continue
                if p.get("quartos") and v.get("quartos") and p["quartos"] != v["quartos"]:
                    continue
                pc, vc = p.get("condominio") or 0, v.get("condominio") or 0
                if (pc > 0 and vc > 0 and abs(pc - vc) > max(30, 0.10 * max(pc, vc))
                        and _rua(p) and _rua(v) and not _ruas_batem(p, v, numero=False)):
                    continue                  # outra rua e outro condomínio: são apartamentos diferentes
                mesmo_bairro = sem_acento(p.get("bairro")) and sem_acento(p.get("bairro")) == sem_acento(v.get("bairro"))
                if _perto(p, v, 0.006) or mesmo_bairro:
                    dono = p; break
            if dono:
                break
        if dono:
            _absorver(dono, v)
            dono["total"] = dono["aluguel"] + max(0, dono.get("condominio") or 0)
        else:
            baldes.setdefault((cid, alug, area), []).append(v)
            saida.append(v)
    return saida

def agrupar_venda(lista):
    """O mesmo apartamento à venda costuma estar em vários sites e em várias imobiliárias do mesmo site.
    Junta quem tem mesmo preço, área igual (±1 m²), no mesmo bairro ou a ~60 m, quartos/vagas compatíveis (0 = não informado),
    condomínio parecido (±30 ou ±10%; se um não informa, a área tem que ser idêntica) e rua compatível quando os dois informam.
    Aparece a versão mais recente; as outras viram 'também em'."""
    baldes, saida = {}, []
    for v in _mais_recente_primeiro(lista):
        if not v.get("preco") or not v.get("area"):
            saida.append(v); continue
        cid, preco, area = sem_acento(v.get("cidade")), int(round(v["preco"])), int(round(v["area"]))
        dono = None
        for a in (area - 1, area, area + 1):
            for q in baldes.get((cid, preco, a), []):
                if mesmo_anuncio(q, v, "preco"):
                    dono = q; break
                if abs(q["area"] - v["area"]) > 1: continue
                # QuintoAndar e Loft anunciam cada unidade uma só vez: no mesmo site, só junta com todos os valores iguais (acima)
                if q["fonte"] == v["fonte"] and v["fonte"] in ("QuintoAndar", "Loft"): continue
                perto = _perto(q, v, 0.0006)
                # mesmo ponto, preço e área: condomínio e nº de quartos que divergem entre sites são diferença de cadastro, não outro apartamento
                if q.get("quartos") and v.get("quartos") and abs(q["quartos"] - v["quartos"]) > (1 if perto else 0): continue
                if q.get("vagas") and v.get("vagas") and q["vagas"] != v["vagas"]: continue
                qc, vc = q.get("condominio") or 0, v.get("condominio") or 0
                if qc and vc:
                    if not perto and abs(qc - vc) > max(30, 0.10 * max(qc, vc)): continue
                elif q["area"] != v["area"]: continue
                ra, rb = _rua(q), _rua(v)
                if ra and rb and ra not in rb and rb not in ra: continue
                bq, bv = sem_acento(q.get("bairro")), sem_acento(v.get("bairro"))
                if not (perto or (bq and bq == bv) or (ra and ra == rb)): continue
                dono = q; break
            if dono: break
        if dono:
            _absorver(dono, v)
        else:
            baldes.setdefault((cid, preco, area), []).append(v)
            saida.append(v)
    return saida

# ---------------- Edifício dos Bancários (Rua São Sebastião 78, Ingá) ----------------
# Uma rotina diária na nuvem procura anúncios do prédio em qualquer site e grava no ramo claude/bancarios.
# Aqui só lemos esse arquivo: anúncio novo vira issue no GitHub (e-mail) e faixa no site por 48 h.
BANC_URL = "https://raw.githubusercontent.com/amsa2diop/mapa-alugueis/claude/bancarios/bancarios.json"

def _abrir_issue_bancarios(novos):
    tok, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
    if not tok or not repo: return False
    def linha(a):
        det = " · ".join(filter(None, [a.get("neg"), f"R$ {a['preco']:,.0f}".replace(",", ".") if a.get("preco") else "",
                                       f"{a['area']:.0f} m²" if a.get("area") else "", f"{a['quartos']} quartos" if a.get("quartos") else ""]))
        return f"- **{a.get('site') or 'site'}** — {det}\n  {a['url']}"
    corpo = ("@amsa2diop anúncio novo no Edifício dos Bancários (Rua São Sebastião 78, Ingá):\n\n"
             + "\n".join(linha(a) for a in novos) + "\n\nLista completa: https://github.com/amsa2diop/mapa-alugueis/blob/claude/bancarios/bancarios.json")
    titulo = f"Edifício dos Bancários: {len(novos)} anúncio{'s' if len(novos) > 1 else ''} novo{'s' if len(novos) > 1 else ''}"
    req = urllib.request.Request(f"https://api.github.com/repos/{repo}/issues", method="POST",
                                 data=json.dumps({"title": titulo, "body": corpo}).encode(),
                                 headers={"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json", "User-Agent": UA})
    try:
        urllib.request.urlopen(req, timeout=30).read(); return True
    except Exception as e:
        log("Bancários: não consegui abrir a issue:", repr(e)[:150]); return False

def ler_bancarios(meta, t):
    try:
        d = http_json(BANC_URL + f"?t={int(t.timestamp())}")
    except Exception as e:
        log("Bancários: não li a lista:", repr(e)[:120]); return
    ativos = [a for a in d.get("anuncios", []) if a.get("ativo") and a.get("url")]
    avisados = set(meta.get("bancarios_avisados") or [])
    novos = [a for a in ativos if not a.get("semente") and a["url"] not in avisados]
    if novos and _abrir_issue_bancarios(novos):
        meta["bancarios_avisados"] = sorted(avisados | {a["url"] for a in novos})
    meta["bancarios"] = [a for a in ativos if not a.get("semente")]
    log(f"Bancários: {len(ativos)} ativos, {len(novos)} novos para avisar")

# ---------------- imóveis à venda (VivaReal e QuintoAndar, só na área desenhada) ----------------
VENDA = DADOS / "venda.json"
VENDA_MAX = 1_000_000     # teto da coleta de venda (o filtro fino fica na página)
VENDA_HORAS = 6           # a venda muda devagar; coleta a cada 6 h


# ---------------- venda nas outras fontes (Chaves na Mão, imobiliárias Kenlo, Loft, OLX) ----------------
# Reaproveita os leitores do aluguel: o item sai com o mesmo formato e vira "venda" (preco; aluguel = total = 0).
def _como_venda(it, preco, prefixo):
    if not it or not preco: return None
    it.update({"neg": "venda", "preco": preco, "aluguel": 0, "total": 0})
    it["id"] = prefixo + it["id"].split("-", 1)[1]
    return it

def coletar_chavesnamao_venda(bairros=None, max_pag=40):
    itens, paginas = {}, 0
    for cid, lista in (bairros or BAIRROS_BUSCA).items():
        for b in lista:
            pg, total = 1, 0
            while True:
                url = f"https://www.chavesnamao.com.br/apartamentos-a-venda/rj-{cid}/{b}/" + (f"?pg={pg}" if pg > 1 else "")
                try:
                    total, anuncios, pontos = cnm_pagina(url, ("SELL", "sale", "SALE"))
                except Exception as e:
                    log("Chaves na Mão venda: erro em", url, repr(e)[:100]); break
                paginas += 1
                for o in anuncios:
                    pr = _d(o.get("prices"))
                    preco = num(pr.get("rawPrice")) or _brl(pr.get("main"))
                    o = {**o, "prices": {**pr, "rawPrice": preco or 1}}   # cnm_item exige preço
                    it = _como_venda(cnm_item(o, pontos.get(o["id"]), CIDADE_NOME[cid]), preco, "cnmv-")
                    if it: itens[it["id"]] = it
                if not anuncios or pg * 30 >= total or pg >= max_pag: break
                pg += 1
                time.sleep(random.uniform(0.8, 1.5))
    log(f"Chaves na Mão venda: {paginas} páginas, {len(itens)} anúncios")
    return list(itens.values())

def coletar_imobiliarias_venda(bairros_niteroi=None):
    cache = carregar(GEOCACHE, {})
    itens, paginas = {}, 0
    for imob, site in KENLO_SITES.items():
        antes = len(itens)
        for b in (bairros_niteroi or BAIRROS_BUSCA.get("niteroi", [])):
            for n in range(1, 41):
                url = f"{site}/imoveis/a-venda/apartamento/niteroi/{b}" + (f"?pagina={n}" if n > 1 else "")
                try:
                    objs = kenlo_pagina(_get_html(url))
                except Exception as e:
                    if not (isinstance(e, urllib.error.HTTPError) and e.code == 404):
                        log(f"Imobiliárias venda: {imob} falhou em {url}: {repr(e)[:80]}")
                    break
                paginas += 1
                novos = 0
                for o in objs:
                    preco = _faixa(o.get("sale_price"))
                    it = _como_venda(kenlo_item({**o, "rent_price": preco or 1}, imob, site), preco, "imobv-")
                    if it and it["id"] not in itens:
                        it["url"] = site + (o.get("url") or "")
                        it["zap"], it["tel"] = contato_do_site(site)
                        itens[it["id"]] = it; novos += 1
                if len(objs) < 12 or novos == 0: break
                time.sleep(random.uniform(0.6, 1.2))
        log(f"Imobiliárias venda: {imob}: {len(itens) - antes}")
    for it in itens.values():
        g = geocodificar(it["bairro"], it["cidade"], cache) if it["bairro"] else None
        if g:
            dy, dx = _jitter(it["id"]); it["lat"], it["lng"] = g[0] + dy, g[1] + dx
        else:
            it["lat"] = it["lng"] = None
    salvar(GEOCACHE, cache)
    log(f"Imobiliárias venda: {paginas} páginas, {len(itens)} anúncios")
    return list(itens.values())

def coletar_loft_venda(cidades=(("rj/rio-de-janeiro", "Rio de Janeiro"), ("rj/niteroi", "Niterói"))):
    itens, falhas = {}, []
    for cid, nome in cidades:
        pag, total = 1, 1
        while pag <= max(total, 1) and pag <= 40:
            lst, ok = [], False
            for _ in range(6):
                try:
                    l, t = loft_pagina(f"{LOFT}/venda/apartamentos/{cid}" + (f"?pagina={pag}" if pag > 1 else ""))
                except Exception:
                    l, t = None, 0
                if l is not None and all(sem_acento((L.get("address") or {}).get("city")) == sem_acento(nome) for L in l):
                    lst, ok = l, True
                    if pag == 1: total = t
                    break
                time.sleep(random.uniform(1.0, 2.5))
            if not ok: falhas.append(f"{cid} p{pag}")
            for L in lst:
                if L.get("transactionType") != "FOR_SALE": continue
                preco = num(L.get("price") or L.get("salePrice"))
                it = _como_venda(loft_item({**L, "transactionType": "FOR_RENT", "rentalPrice": preco or 1}, nome), preco, "loftv-")
                if it:
                    it["url"] = it["url"].replace("tipoTransacao=aluguel", "tipoTransacao=venda")
                    itens[it["id"]] = it
            if ok and not lst: break
            pag += 1
            time.sleep(random.uniform(1.0, 2.0))
    log(f"Loft venda: {len(itens)} anúncios" + (f"; falharam: {falhas}" if falhas else ""))
    return list(itens.values())

OLX_VENDA = "https://www.olx.com.br/imoveis/venda/apartamentos/estado-rj/rio-de-janeiro-e-regiao/"
def coletar_olx_venda(caminhos=None, paginas_por=3, teto=None):
    """Melhor esforço, como no aluguel: só a lista (a página do anúncio bloqueia); para no primeiro bloqueio."""
    try:
        import os
        os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(BASE / ".navegadores"))
        from playwright.sync_api import sync_playwright
    except ImportError:
        log("OLX venda: Playwright não instalado; pulando"); return []
    brutos, paginas, bloqueado = {}, 0, False
    with sync_playwright() as p:
        try:
            b = p.chromium.launch(headless=True, channel="chromium")
        except Exception:
            b = p.chromium.launch(headless=True)
        pg = b.new_context(locale="pt-BR", viewport={"width": 1366, "height": 900}, user_agent=UA).new_page()
        for cam in (caminhos or [x for x in OLX_BAIRROS]):
            for n in range(1, paginas_por + 1):
                url = f"{OLX_VENDA}{cam}?pe={teto or VENDA_MAX}" + (f"&o={n}" if n > 1 else "")
                try:
                    r = pg.goto(url, wait_until="domcontentloaded", timeout=45000); pg.wait_for_timeout(2500)
                except Exception as e:
                    log("OLX venda: erro ao abrir", url, repr(e)[:80]); break
                if (r and r.status >= 400) or "Attention Required" in pg.title() or "Just a moment" in pg.title():
                    log(f"OLX venda: bloqueado (HTTP {r.status if r else '?'}) após {paginas} páginas"); bloqueado = True; break
                paginas += 1
                ads = olx_anuncios_da_pagina(pg.content())
                for a in ads: brutos[a["listId"]] = a
                if len(ads) < 30: break
                time.sleep(random.uniform(2.0, 4.0))
            if bloqueado: break
        b.close()
    cache = carregar(GEOCACHE, {})
    itens = []
    for a in brutos.values():
        preco = _brl(a.get("price") or a.get("priceValue"))
        it = _como_venda(olx_item(a), preco, "olxv-")
        if not it or not it["bairro"] or sem_acento(it["cidade"]) not in CIDADES_OK: continue
        g = geocodificar(it["bairro"], it["cidade"], cache)
        if not g: continue
        dy, dx = _jitter(it["id"]); it["lat"], it["lng"] = g[0] + dy, g[1] + dx
        itens.append(it)
    salvar(GEOCACHE, cache)
    log(f"OLX venda: {paginas} páginas, {len(brutos)} anúncios, {len(itens)} com local")
    return itens

def _vr_venda_req(cidade, bairro, frm, pmin, pmax, campos=VR_CAMPOS, tam=VR_TAM):
    q = {"business": "SALE", "listingType": "USED", "unitTypes": "APARTMENT,HOME,CONDOMINIUM", "usageTypes": "RESIDENTIAL",
         "addressCity": cidade, "addressState": "Rio de Janeiro", "addressCountry": "Brasil", "addressNeighborhood": bairro,
         "size": str(tam), "from": str(frm), "includeFields": campos, "categoryPage": "RESULT",
         "priceMin": str(pmin), "priceMax": str(pmax)}
    d = http_json(VR_URL + "?" + urllib.parse.urlencode(q), VR_HDR)["search"]
    return d.get("totalCount", 0), (d.get("result") or {}).get("listings", [])

def _vr_venda_faixa(cidade, bairro, pmin, pmax, saida):
    total, _ = _vr_venda_req(cidade, bairro, 0, pmin, pmax, "search(totalCount)", 1)
    if total > VR_FROM_MAX + VR_TAM and pmax - pmin > 5000:
        meio = (pmin + pmax) // 2
        _vr_venda_faixa(cidade, bairro, pmin, meio, saida); _vr_venda_faixa(cidade, bairro, meio + 1, pmax, saida); return
    frm = 0
    while frm < min(total, VR_FROM_MAX + VR_TAM):
        _, ls = _vr_venda_req(cidade, bairro, frm, pmin, pmax)
        for x in ls:
            it = vr_item(x, "SALE")
            if it: saida[it["id"]] = it
        if not ls: break
        frm += VR_TAM
        time.sleep(random.uniform(0.8, 1.6))

def _aneis(perim):
    for f in (perim or {}).get("features", []):
        g = f.get("geometry") or {}
        for poli in [g["coordinates"]] if g.get("type") == "Polygon" else g.get("coordinates", []) if g.get("type") == "MultiPolygon" else []:
            yield poli[0]

def _qa_venda(perim):
    itens = {}
    try:
        extras = retangulos_escopo(perim)
    except Exception as e:
        extras = []; log("QuintoAndar venda: bairros fora das áreas falharam:", repr(e)[:120])
    for anel in list(_aneis(perim)) + extras:  # um retângulo por polígono (Rio e Niterói não viram um retângulo só com a baía no meio)
        for it in _qa_venda_ret([c[0] for c in anel], [c[1] for c in anel]): itens[it["id"]] = it
    return list(itens.values())

def _qa_venda_ret(lngs, lats):
    base = [("fields[%d]" % i, f) for i, f in enumerate(["id", "location", "salePrice", "condominium", "iptu", "area", "bedrooms",
            "bathrooms", "parkingSpots", "address", "neighbourhood", "regionName", "city", "type", "imageList", "amenities"])] + [
        ("context.deviceId", "buscador-local"), ("context.listShowing", "true"), ("context.mapShowing", "true"),
        ("context.numPhotos", "4"), ("context.isSSR", "false"), ("filters.businessContext", "SALE"),
        ("filters.location.coordinate.lat", str((min(lats) + max(lats)) / 2)), ("filters.location.coordinate.lng", str((min(lngs) + max(lngs)) / 2)),
        ("filters.location.viewport.east", str(max(lngs) + .01)), ("filters.location.viewport.north", str(max(lats) + .01)),
        ("filters.location.viewport.south", str(min(lats) - .01)), ("filters.location.viewport.west", str(min(lngs) - .01)),
        ("filters.location.countryCode", "BR"), ("filters.priceRange[0].costType", "SALE_PRICE"),
        ("filters.priceRange[0].range.min", "0"), ("filters.priceRange[0].range.max", str(VENDA_MAX)),
        ("filters.availability", "ANY"), ("filters.occupancy", "ANY"),
        ("filters.houseSpecs.houseTypes[0]", "APARTMENT"), ("filters.houseSpecs.houseTypes[1]", "HOUSE"), ("filters.origin", "HYBRID")]
    hdr = {"Origin": "https://www.quintoandar.com.br", "Referer": "https://www.quintoandar.com.br/"}
    itens, off = [], 0
    while True:
        d = http_json(QA_URL + "?" + urllib.parse.urlencode(base + [("pagination.pageSize", "500"), ("pagination.offset", str(off))]), hdr)
        hits = d["hits"]["hits"]; total = d["hits"]["total"]["value"]
        for h in hits:
            x = h["_source"]; loc = x.get("location") or {}; tipo = tipo_imovel(x.get("type"))
            if not loc.get("lat") or not tipo or not x.get("salePrice"): continue
            itens.append({"id": f"qv-{x['id']}", "fonte": "QuintoAndar", "tipo": tipo, "neg": "venda",
                "url": f"https://www.quintoandar.com.br/imovel/{x['id']}/comprar", "lat": loc["lat"], "lng": loc["lon"], "aprox": False,
                "preco": num(x.get("salePrice")), "aluguel": 0, "total": 0, "condominio": num(x.get("condominium")), "iptu": num(x.get("iptu")),
                "fotos": [f"https://www.quintoandar.com.br/img/med/{f}" for f in (x.get("imageList") or [])[:MAX_FOTOS]],
                "area": num(x.get("area")), "quartos": int(num(x.get("bedrooms"))), "banheiros": int(num(x.get("bathrooms"))),
                "vagas": int(num(x.get("parkingSpots"))), "bairro": x.get("neighbourhood") or x.get("regionName") or "",
                "cidade": x.get("city") or "", "endereco": x.get("address") or "", "sinais": sinais_de(x.get("amenities"), True)})
        off += len(hits)
        if not hits or off >= total: break
        time.sleep(1.5)
    return itens

VENDA_PARTES = 6   # a venda é coletada em 6 partes, uma por rodada horária (tudo se renova a cada 6 h)

def coletar_venda(estado, t, parte):
    """Uma parte da venda por rodada; o que não é desta parte fica como estava.
    VivaReal e Chaves na Mão: bairros divididos entre as partes. QuintoAndar, imobiliárias, Loft e OLX: uma parte cada."""
    perim = ler_perimetro()
    bairros = sorted({(v.get("cidade"), v.get("bairro")) for v in estado.values()
                      if v["fonte"] == "VivaReal" and v.get("lat") and v.get("bairro") and v.get("cidade")
                      and na_area(v, perim)})
    meus = [b for i, b in enumerate(bairros) if i % VENDA_PARTES == parte]
    pares = [(cid, b) for cid, lst in sorted(BAIRROS_BUSCA.items()) for b in lst]
    cnm = {}
    for i, (cid, b) in enumerate(pares):
        if i % VENDA_PARTES == parte: cnm.setdefault(cid, []).append(b)
    antigo = {k: v for k, v in carregar(VENDA, {}).items() if isinstance(v, dict)}
    novos, refeito = {}, []   # refeito: (fonte, filtro) dos grupos lidos nesta parte, para trocar os antigos

    for cidade, bairro in meus:
        tmp = {}
        try:
            _vr_venda_faixa(cidade, bairro, 1, VENDA_MAX, tmp)
            novos.update(tmp); refeito.append(("VivaReal", lambda v, b=bairro: sem_acento(v.get("bairro")) == sem_acento(b)))
        except Exception as e:
            log(f"Venda VivaReal {bairro}: falhou", repr(e)[:100])
    try:
        if any(cnm.values()):
            L = coletar_chavesnamao_venda({k: v for k, v in cnm.items() if v}, max_pag=15)
            novos.update({it["id"]: it for it in L if it["preco"] <= VENDA_MAX})
            alvo = {sem_acento(b.replace("-", " ")) for v in cnm.values() for b in v}
            refeito.append(("Chaves na Mão", lambda v, a=alvo: sem_acento(v.get("bairro")) in a))
    except Exception as e:
        log("Venda Chaves na Mão falhou:", repr(e)[:150])
    try:   # Lopes (rede): os mesmos bairros desta parte; a busca de um bairro já traz os vizinhos
        if any(cnm.values()):
            L = coletar_lopes("venda", {k: v for k, v in cnm.items() if v})
            novos.update({it["id"]: it for it in L})
            ids_l = {it["id"] for it in L}
            refeito.append(("Imobiliárias", lambda v, i=ids_l, a={sem_acento(b.replace("-", " ")) for v2 in cnm.values() for b in v2}:
                            v.get("id", "").startswith("lopesv-") and (v["id"] in i or sem_acento(v.get("bairro")) in a)))
    except Exception as e:
        log("Venda Lopes falhou:", repr(e)[:150])
    unica = {0: ("QuintoAndar", lambda: _qa_venda(perim)), 1: ("Imobiliárias", lambda: coletar_imobiliarias_venda() + venda_imob_rio()),
             3: ("OLX", coletar_olx_venda)}.get(parte)   # Loft (parte 2) fora: 403 e robots.txt, ver acima
    olx_recente = any(v.get("fonte") == "OLX" and v.get("lido") and t - datetime.fromisoformat(v["lido"]) < timedelta(hours=20)
                      for v in antigo.values())
    if unica and not (unica[0] == "OLX" and olx_recente):   # OLX: no máximo uma leitura por dia (bloqueia fácil)
        nome, f = unica
        try:
            with _prazo(25 * 60, f"Venda {nome}"):
                L = [it for it in f() if it.get("preco") and it["preco"] <= VENDA_MAX]
            for it in L: it["lido"] = iso(t)
            if L or nome != "OLX":   # OLX bloqueado: mantém a leitura anterior
                # a Lopes (também "Imobiliárias") tem leitura própria, por bairro: não é trocada aqui
                novos.update({it["id"]: it for it in L}); refeito.append((nome, lambda v: not str(v.get("id", "")).startswith("lopesv-")))
        except Exception as e:
            log(f"Venda {nome} falhou:", repr(e)[:150])

    saida = {}
    for k, v in antigo.items():
        if any(v.get("fonte") == f and filtro(v) for f, filtro in refeito):
            if k in novos or v.get("fonte") not in VERIFICAVEIS:
                continue   # trocado pela leitura nova (ou fonte sem como conferir o link: sai como antes)
            v["ausente"] = v.get("ausente") or iso(t)   # a busca não mostrou: a reverificação dos links decide
        saida[k] = v
    fontes_antes = {k.split("-")[0] for k in antigo}
    for k, it in novos.items():
        a = antigo.get(k) or {}
        it["primeiro"] = a.get("primeiro") or it.get("criado") or iso(t)
        if a.get("preco") and a["preco"] != it["preco"]:
            it["preco_anterior"] = a["preco"]
        elif a.get("preco_anterior"):
            it["preco_anterior"] = a["preco_anterior"]
        it["inicial"] = bool(it.get("inicial")) or k.split("-")[0] not in fontes_antes or bool(a.get("inicial"))   # fonte nova: nada aparece como "novo"
        saida[k] = it
    from collections import Counter
    log(f"Venda parte {parte + 1}/{VENDA_PARTES}: {len(meus)} bairros VivaReal, {len(novos)} lidos;",
        dict(Counter(v["fonte"] for v in saida.values())))
    return saida

# Traçado das ruas (OpenStreetMap, via Overpass): baixado 1 vez por mês para a área do mapa.
RUAS_OSM = DADOS / "ruas_osm.json"
RUAS_BBOX = (-23.00, -43.29, -22.87, -43.08)   # sul, oeste, norte, leste: Tijuca à Zona Sul e Niterói (Centro a Icaraí)
_PREP_RUA = {"de", "da", "do", "das", "dos", "e"}

def _nome_rua(end):
    """Nome da rua para comparar com o OpenStreetMap: sem tipo (Rua, Av.), sem "de/da/do", sem número."""
    p = [w for w in _partes_rua(end)[1].split() if w not in _PREP_RUA]
    if len(p) > 1 and p[0] in _TIPOS_RUA: p = p[1:]   # "Rua Ladeira do Castro"
    return " ".join(p)

def _ruas_osm(t=None):
    d = carregar(RUAS_OSM, {})
    t = t or agora()
    if d.get("ruas") and d.get("lido") and t - datetime.fromisoformat(d["lido"]) < timedelta(days=30):
        return d["ruas"]
    q = '[out:json][timeout:180];way["highway"]["name"](%s,%s,%s,%s);out geom qt;' % RUAS_BBOX
    try:
        req = urllib.request.Request("https://overpass-api.de/api/interpreter", data=urllib.parse.urlencode({"data": q}).encode(),
                                     headers={"User-Agent": "amsa-imoveis/1.0 (mapa de anuncios; uso mensal)"})
        with urllib.request.urlopen(req, timeout=240) as r:
            el = json.load(r).get("elements") or []
    except Exception as e:
        log("Ruas OSM: não consegui baixar o traçado:", repr(e)[:120]); return d.get("ruas") or {}
    ruas = {}
    for w in el:
        n = _nome_rua(w["tags"]["name"])
        if n and len(w.get("geometry") or []) > 1:
            ruas.setdefault(n, []).append([[round(g["lat"], 5), round(g["lon"], 5)] for g in w["geometry"]])
    if len(ruas) > 1000:
        salvar(RUAS_OSM, {"lido": iso(t), "ruas": ruas}); log(f"Ruas OSM: {len(ruas)} nomes de rua baixados")
        return ruas
    return d.get("ruas") or {}

_TITULOS_RUA = {"jornalista", "professor", "professora", "general", "coronel", "comendador", "desembargador", "engenheiro", "senador",
                "deputado", "marechal", "almirante", "presidente", "visconde", "barao", "baronesa", "marques", "conde", "condessa",
                "capitao", "tenente", "major", "ministro", "vereador", "padre", "frei", "monsenhor", "dom", "dona", "prefeito",
                "governador", "maestro", "embaixador", "brigadeiro", "conselheiro", "escritor", "poeta", "min", "minst"}

def _sem_titulo(nome):
    """"jornalista irineu marinho" -> "irineu marinho": o anúncio costuma omitir o título. Sobram pelo menos 2 palavras."""
    p = nome.split()
    while len(p) > 2 and p[0] in _TITULOS_RUA: p = p[1:]
    return " ".join(p)

def _indice_ruas(ruas):
    """As ruas também pelo nome sem título, juntando os traçados (vale a mais perto do ponto do anúncio)."""
    idx = dict(ruas)
    for n, linhas in ruas.items():
        curto = _sem_titulo(n)
        if curto != n: idx[curto] = idx.get(curto, []) + linhas
    return idx

def _perto_da_rua(lat, lng, linhas):
    """Distância (m) do ponto até a rua e o ponto da rua mais próximo."""
    import math
    kx, ky = math.cos(math.radians(lat)) * 111320, 110574
    melhor, ponto = float("inf"), None
    for L in linhas:
        for (a, b), (c, d) in zip(L, L[1:]):
            ax, ay, bx, by = (b - lng) * kx, (a - lat) * ky, (d - lng) * kx, (c - lat) * ky
            dx, dy = bx - ax, by - ay; l2 = dx * dx + dy * dy
            u = 0 if not l2 else max(0.0, min(1.0, -(ax * dx + ay * dy) / l2))
            px, py = ax + u * dx, ay + u * dy; dd = px * px + py * py
            if dd < melhor: melhor, ponto = dd, (lat + py / ky, lng + px / kx)
    return math.sqrt(melhor), ponto

_NAO_RUA = {"para", "de", "do", "da", "dos", "das", "com", "sem", "e", "que", "em", "no", "na", "nos", "nas", "a", "o", "ou", "principal", "interna", "particular", "sem"}
_TIPO_TXT = r"(rua|r\.|avenida|av\.?|travessa|trav\.?|tv\.?|pra[çc]a|p[çc]a\.?|estrada|estr\.?|largo|alameda|al\.|ladeira|boulevard)"
# "próximo à Rua X", "a 2 quadras da Rua X", "esquina com a Rua X": é outra rua, não a do imóvel
_PERTO_TXT = re.compile(r"(pr[oó]xim[oa]s?|perto|esquina|ao lado|entre|paralela|transversal|travessa d[ae]|vizinh[oa]|"
                        r"quadras?|passos|metros|\d+\s*m\b|minutos?|min\b|acesso|sa[ií]da|vista|fundos|frente para|junto|juntinho|colad[oa]|defronte|em frente|al[eé]m|metr[oô]|esta[çc][aã]o|shopping)\W+(?:[\w-]+\W+){0,3}$", re.I)

# o texto diz que o imóvel fica ali: "situado na", "localizado em", "a uma quadra da praia, na"
_AQUI_FORTE = re.compile(r"(\b(situad[oa]|localizad[oa]|sit[oa]|fica(ndo)?)\s+(na|à|em)|quadras?\s+da\s+praia,?\s+na)\s+$", re.I)
_AQUI = re.compile(r"\b(apartamento|apto|ap|casa|im[oó]vel|cobertura|kitnet|studio|conjugado)\b[^.!?\n]{0,45}?\b(na|à)\s+$", re.I)

def _mesma_rua(a, b):
    """Mesma rua apesar da grafia: "Morais"/"Moraes", "Boa Ventura"/"Boaventura", nome cortado ou sem título."""
    import difflib
    def limpo(n):   # sem número, complemento e título
        p = re.split(r"\s\d", n)[0].split()
        return "".join([w for w in p if w not in _TITULOS_RUA] or p)
    a, b = limpo(a), limpo(b)
    return bool(a and b) and (a.startswith(b) or b.startswith(a) or difflib.SequenceMatcher(None, a, b).ratio() >= 0.8)


def _cita_rua(textos, atual):
    """O texto também cita a rua que a fonte informou (mesmo com grafia que o mapa não tem, ex.: "Ladislau Neto/Netto")."""
    n = len(atual.split())
    for txt in textos:
        for m in re.finditer(rf"\b{_TIPO_TXT}\s+([^\n,;:()!?/|•*]{{3,80}})", txt, re.I):
            p = re.findall(r"[\wÀ-ú'’]+", m.group(2))
            if any(_mesma_rua(_nome_rua("rua " + " ".join(p[:k])), atual) for k in (n, n + 1, n + 2) if p[:k] and len(p) >= n):
                return True
    return False

def ruas_do_texto(lista, ruas=None):
    """A rua escrita no título ou na descrição vale mais que o endereço da fonte (a OLX põe o endereço do CEP, que às vezes é
    de outra rua). Acha "Rua/Av./Travessa ..." no texto, corta o nome pelo que existe no OpenStreetMap perto do ponto
    (até 3 km) e, se for outra rua, troca o endereço; corrigir_ruas leva o ponto para essa rua depois.
    Na OLX e em quem não tem rua, basta a citação não ser referência ("próximo à", "a 2 quadras da"). Nas outras fontes, que
    mandam o endereço, o texto precisa dizer que o imóvel fica ali ("situado na", "apartamento na") e praça não troca rua."""
    ruas = ruas if ruas is not None else _ruas_osm()
    if not ruas:
        return 0
    ruas = _indice_ruas(ruas)
    trocados = 0
    for it in lista:
        tem = it.get("fonte") != "OLX" and bool((it.get("endereco") or "").strip())
        atual = _nome_rua(it.get("endereco") or "")
        achou = None
        textos = (it.get("titulo") or "", (it.get("descricao") or "")[:2000])
        if tem and atual and _cita_rua(textos, atual):
            continue
        for txt in textos:
            for m in re.finditer(rf"\b{_TIPO_TXT}\s+([^\n,;:()!?/|•*]{{3,80}})", txt, re.I):
                antes = txt[max(0, m.start() - 70):m.start()]
                forte = _AQUI_FORTE.search(antes)
                if not forte and _PERTO_TXT.search(antes[-45:]):
                    continue
                if tem and (not (forte or _AQUI.search(antes)) or m.group(1).lower().startswith(("pra", "pç", "pc", "largo"))):
                    continue
                pal = []
                for w in re.findall(r"[\wÀ-ú'’.-]+|[-–—|]", m.group(2)):
                    if re.fullmatch(r"[-–—|.]+|\d+\w*", w) or len(pal) >= 7:   # "Rua X - 2 quartos", "Rua X 46"
                        break
                    pal.append(w)
                if not pal or sem_acento(pal[0]).lower() in _NAO_RUA:
                    continue
                for k in range(len(pal), 0, -1):   # o nome mais longo que existe no mapa
                    nome = _nome_rua(f"{m.group(1)} {' '.join(pal[:k])}")
                    if nome not in ruas: nome = _sem_titulo(nome)
                    if len(nome) < 4 or nome not in ruas:
                        continue
                    if it.get("lat") is not None and _perto_da_rua(it["lat"], it["lng"], ruas[nome])[0] > 3000:
                        continue
                    while k > 1 and pal[k - 1].lower() in _NAO_RUA: k -= 1   # "Rua Riachuelo e ..."
                    achou = (m.group(1), " ".join(pal[:k]), nome)
                    break
                if achou:
                    break
            if achou:
                break
        if not achou or _mesma_rua(achou[2], atual):
            continue
        t0 = re.sub(r"[^a-z]", "", sem_acento(achou[0]).lower())
        tipo = "largo" if t0 == "largo" else "boulevard" if t0 == "boulevard" else _TIPOS_RUA.get(t0, "rua")
        nome_bonito = " ".join(w if w.lower() not in _PREP_RUA else w.lower() for w in achou[1].strip(" .-").title().split())
        it["endereco"] = f"{({'praca': 'Praça'}).get(tipo, tipo.title())} {nome_bonito}"
        it["rua_texto"] = True
        trocados += 1
    log(f"Ruas do texto: {trocados} anúncios com a rua escrita no anúncio no lugar do endereço do CEP")
    return trocados

def corrigir_ruas(itens, limite=None):
    """A rua escrita no anúncio vale mais que a coordenada da fonte. Com o traçado das ruas do OpenStreetMap, confere se o
    ponto está na rua do anúncio; se não está, leva o ponto para o lugar mais próximo dessa rua (localização aproximada).
    Vale para pontos aproximados (centro do bairro, ponto do portal) a partir de 40 m e para os exatos a partir de 70 m."""
    import difflib
    ruas = _ruas_osm()
    if not ruas:
        return
    ruas = _indice_ruas(ruas)
    nomes, achar = list(ruas), {}
    movidos = sem_rua = 0
    for it in itens:
        end = (it.get("endereco") or "").strip()
        if not end or it.get("lat") is None:
            continue
        n = _nome_rua(end)
        if len(n) < 4:
            continue
        if n not in ruas: n = _sem_titulo(n)
        if n not in achar:   # nome igual; senão parecido (grafia, acento, "Lopes/López"); senão o começo do nome
            c = [n] if n in ruas else difflib.get_close_matches(n, nomes, 4, 0.86)
            if not c and len(n.split()) >= 2:
                c = [k for k in nomes if len(k) > len(n) and difflib.SequenceMatcher(None, n, k[:len(n)]).ratio() >= 0.9][:4]
            achar[n] = c
        if not achar[n]:
            sem_rua += 1; continue
        d, ponto = min((_perto_da_rua(it["lat"], it["lng"], ruas[k]) for k in achar[n]), key=lambda r: r[0])
        # exato a mais de 70 m do eixo da rua já é a rua do lado (na Tijuca as paralelas ficam a ~100 m)
        if ponto and (40 if it.get("aprox") else 70) < d < 3000:   # mais de 3 km: rua de mesmo nome em outro lugar; não mexe
            it["lat"], it["lng"], it["aprox"] = round(ponto[0], 6), round(ponto[1], 6), True
            movidos += 1
    log(f"Ruas conferidas: {movidos} anúncios levados para a rua do anúncio; {sem_rua} com rua que não achei no mapa")

# Aba Sites: para os links cujos anúncios a coleta também lê, conta o que apareceu depois da última visita da pessoa.
# A página compara a data em que a coleta viu cada anúncio pela 1ª vez com o horário em que ela abriu o link.
# Mesmo filtro base dos links: apartamento, 2+ quartos, 65 m²+, condomínio até 800, venda até 450 mil, aluguel+cond. até 3.200.
REGRAS_SITES = {
    "olx-inga-venda": {"fonte": "OLX", "neg": "venda", "bairros": ["inga"]},
    "olx-inga-aluguel": {"fonte": "OLX", "neg": "aluguel", "bairros": ["inga"]},
    "olx-saodomingos-venda": {"fonte": "OLX", "neg": "venda", "bairros": ["sao domingos"]},
    "olx-saodomingos-aluguel": {"fonte": "OLX", "neg": "aluguel", "bairros": ["sao domingos"]},
    "olx-tijuca-venda": {"fonte": "OLX", "neg": "venda", "bairros": ["tijuca"]},
    "olx-tijuca-aluguel": {"fonte": "OLX", "neg": "aluguel", "bairros": ["tijuca"]},
    "selfspin-aluguel": {"quem": "Self Spin", "neg": "aluguel"},
    "lessa-venda": {"quem": "Lessa Imóveis", "neg": "venda"},
    "notini-venda": {"quem": "Notini", "neg": "venda"},
}
# imobiliárias Midas (lidas no PC): os links da aba Sites são da Tijuca
for _n, _u in MIDAS_SITES.items():
    _k = re.sub(r"^https://(www\.)?", "", _u).split(".")[0]
    for _neg in ("venda", "aluguel"):
        REGRAS_SITES[f"midas-{_k}-{_neg}"] = {"quem": _n, "neg": _neg, "bairros": ["tijuca"]}
# outras imobiliárias lidas no PC: links da Tijuca (a Paiva, sem filtro no link, conta Niterói inteira)
for _k, _n, _negs in (("cema", "CEMA", ("venda", "aluguel")), ("enjoy", "Lopes Enjoy", ("venda", "aluguel")),
                      ("miguez", "Miguez", ("venda", "aluguel")), ("maisveloz", "MaisVeloz", ("venda",))):
    for _neg in _negs:
        REGRAS_SITES[f"{_k}-{_neg}"] = {"quem": _n, "neg": _neg, "bairros": ["tijuca"]}
REGRAS_SITES["paiva-venda"] = {"quem": "Paiva Soluções", "neg": "venda"}
# a aba Sites deixa trocar a Tijuca por outro bairro do Rio nos links (chave "<regra>@<bairro>");
# a Miguez não tem o bairro no link e fica sempre na Tijuca
BAIRROS_LINK_RIO = {"santa-teresa": ["santa teresa"], "laranjeiras": ["laranjeiras"], "catete": ["catete"],
                    "gloria": ["gloria"], "fatima": ["fatima", "bairro de fatima"]}
for _k, _r in list(REGRAS_SITES.items()):
    if _r.get("bairros") == ["tijuca"] and not _k.startswith("miguez"):
        for _b, _nomes in BAIRROS_LINK_RIO.items():
            REGRAS_SITES[f"{_k}@{_b}"] = {**_r, "bairros": _nomes}

def novos_por_link(alugueis, vendas):
    def base(v, neg):
        if (v.get("tipo") or "Apartamento") != "Apartamento": return False
        if (v.get("quartos") or 0) < 2: return False
        if v.get("area") and v["area"] < 65: return False
        if (v.get("condominio") or 0) > 800: return False
        if neg == "venda": return 0 < (v.get("preco") or 0) <= 450000
        return 0 < (v.get("total") or 0) <= 3200
    def casa(v, r):
        fontes = {v.get("fonte")} | {t.get("fonte") for t in v.get("tambem") or []}
        quem = {v.get("anunciante")} | {t.get("quem") for t in v.get("tambem") or []}
        if r.get("fonte") and r["fonte"] not in fontes: return False
        if r.get("quem") and r["quem"] not in quem: return False
        if r.get("bairros") and sem_acento(v.get("bairro")) not in r["bairros"]: return False
        return True
    limite = agora().timestamp() - 30 * 86400
    saida = {}
    for chave, r in REGRAS_SITES.items():
        itens = vendas if r["neg"] == "venda" else alugueis
        lst = []
        for v in itens:
            if not (base(v, r["neg"]) and casa(v, r)): continue
            t = _ts(v.get("primeiro")) if v.get("primeiro") else 0
            if t and t >= limite:
                lst.append([v["id"], int(t * 1000)])
        saida[chave] = sorted(lst, key=lambda p: -p[1])[:200]
    return saida

# ---------- alertas no celular (Web Push) ----------
# A página grava em publico/perimetro.alertas: aparelhos inscritos, filtros salvos (com a última vez que cada um foi aberto)
# e ruas ocultas. A cada rodada: anúncio que passa num filtro salvo e que a coleta viu depois do último aviso → alerta.
# O número no ícone = anúncios novos (sem repetir) desde a última vez que a pessoa abriu cada filtro.
ALERTAS = DADOS / "alertas.json"
LIM_FAIXA = {"total": 15000, "aluguel": 15000, "condominio": 4000, "area": 300, "preco": 1000000}
_TIPOS_RUA = {"r": "rua", "rua": "rua", "av": "avenida", "avenida": "avenida", "tv": "travessa", "trav": "travessa", "travessa": "travessa",
              "al": "alameda", "alameda": "alameda", "est": "estrada", "estr": "estrada", "estrada": "estrada", "praca": "praca",
              "pca": "praca", "pc": "praca", "ladeira": "ladeira", "lad": "ladeira"}
_ABREV_RUA = {"prof": "professor", "gen": "general", "cel": "coronel", "mal": "marechal", "alm": "almirante", "sen": "senador",
              "dep": "deputado", "pres": "presidente", "visc": "visconde", "mq": "marques", "eng": "engenheiro", "cap": "capitao",
              "ten": "tenente", "sto": "santo", "sta": "santa"}

def _partes_rua(end):
    p = re.sub(r"[^a-z0-9 ]+", " ", re.split(r",| - ", sem_acento(end))[0]).split()
    tipo = _TIPOS_RUA[p.pop(0)] if len(p) > 1 and p[0] in _TIPOS_RUA else ""
    while len(p) > 1 and re.fullmatch(r"\d+|n|no|numero", p[-1]): p.pop()
    return tipo, " ".join(_ABREV_RUA.get(w, w) for w in p if w not in ("dr", "dra", "doutor", "doutora"))

def _tnovo(v):
    t = v.get("desde") or v.get("primeiro")
    return _ts(t) * 1000 if t else 0

def _passa_preset(v, d, venda, perim_sel, ruas):
    fx = d.get("faixas") or {}
    def faixa(k, x):
        a, b = (fx.get(k) or [0, LIM_FAIXA[k]])[:2]
        return x >= a and (b >= LIM_FAIXA[k] or x <= b)
    if d.get("fontes") and v.get("fonte") not in d["fontes"]: return False
    if venda and d.get("cx") == "so" and v.get("fonte") != "Caixa": return False   # filtro "Só da Caixa"
    if venda:
        if not (faixa("preco", v.get("preco") or 0) and faixa("condominio", v.get("condominio") or 0)): return False
    else:
        if not faixa("total", v.get("total") or 0): return False
        if d.get("detalhe") and not (faixa("aluguel", v.get("aluguel") or 0) and faixa("condominio", v.get("condominio") or 0)): return False
    if d.get("banheiros") and v.get("banheiros") and v["banheiros"] < d["banheiros"]: return False
    if d.get("vagas") and (v.get("vagas") or 0) < d["vagas"]: return False
    if v.get("area") and not faixa("area", v["area"]): return False
    if not v.get("area") and d.get("semArea") is False: return False   # "Mostrar anúncios sem área informada" desmarcado
    if d.get("tipo", "todos") != "todos" and (v.get("tipo") or "Apartamento") != d["tipo"]: return False
    qx = d.get("qx")
    if qx and v.get("quartos") and min(int(v["quartos"]), 4) not in qx: return False   # quartos escolhidos um a um (4 = 4 ou mais)
    if not qx and d.get("quartos") and v.get("quartos") and v["quartos"] < d["quartos"]: return False
    if ruas and v.get("endereco"):
        tipo, nome = _partes_rua(v["endereco"]); cid = sem_acento(v.get("cidade"))
        if any(nome == r.get("nome") and (not r.get("c") or cid == r["c"]) and (not r.get("tipo") or not tipo or tipo == r["tipo"]) for r in ruas):
            return False
    if perim_sel and v.get("lat") is not None and not no_perimetro(v["lat"], v["lng"], perim_sel, max(margem_de(v), FOLGA_M)): return False
    return True

# ---------- etiquetas de oportunidade (espelho do index.html: etiquetas(), descLocal(), poolRef()) ----------
# Sua cara: obrigatório janela ampla (texto ou ficha, sem janela pequena) e condomínio informado até COND_CARA; o resto só soma.
COND_CARA = 700
# Preço abaixo: R$/m² contra vizinhos parecidos
# (500 m, área ±30%, condomínio ±40%; senão 1 km; senão 500 m sem condomínio; senão o bairro), e a etiqueta vai para os
# 25% da lista do filtro mais abaixo (nunca menos de 10%). Negociável: 3+ meses no ar com data conhecida ou baixou o preço.
def _valor_op(v, venda): return (v.get("preco") if venda else v.get("total")) or 0

def _mediana(l):
    l = sorted(l); h = len(l) // 2
    return l[h] if len(l) % 2 else (l[h - 1] + l[h]) / 2

class _MercadoOp:
    """Grade de vizinhos e medianas por bairro para comparar o R$/m²."""
    def __init__(self, itens):
        self.g, bairro = {}, {}
        for v, vd in itens:
            a, val = v.get("area") or 0, _valor_op(v, vd)
            if v.get("fonte") == "Caixa" or a < 20 or not val: continue
            tipo = v.get("tipo") or "Apartamento"
            if v.get("bairro"):
                for k in self._chaves(v, vd): bairro.setdefault(k, []).append(val / a)
            if v.get("lat") is None or v.get("aprox"): continue
            self.g.setdefault((vd, tipo, int(v["lat"] // 0.005), int(v["lng"] // 0.005)), []).append((v, val / a))
        self.bairro = {k: _mediana(l) for k, l in bairro.items() if len(l) >= 6}
    @staticmethod
    def _porte(a): return "a" if a < 60 else "b" if a < 100 else "c" if a < 150 else "d"
    @staticmethod
    def _faixa_cond(c): return None if not c else "c0" if c < 500 else "c1" if c < 900 else "c2" if c < 1500 else "c3"
    def _chaves(self, v, vd):
        # do mais parecido ao mais geral, como refDe() da página: bairro+porte+condomínio → bairro+condomínio → bairro+porte → bairro
        b = (vd, sem_acento(v.get("cidade")), sem_acento(v.get("bairro")), v.get("tipo") or "Apartamento")
        p, c = self._porte(v["area"]), self._faixa_cond(v.get("condominio"))
        return [k for k in (c and b + (p, c), c and b + (c,), b + (p,), b) if k]
    def _vizinhos(self, v, vd, raio, com_cond):
        tipo, cy, cx, n = v.get("tipo") or "Apartamento", int(v["lat"] // 0.005), int(v["lng"] // 0.005), -(-raio // 500)
        ids, out = {v["id"], *(v.get("iguais") or [])}, []
        for i in range(-n, n + 1):
            for j in range(-n, n + 1):
                for y, pm in self.g.get((vd, tipo, cy + i, cx + j), ()):
                    if y["id"] in ids or abs(y["area"] / v["area"] - 1) > 0.3: continue
                    dy, dx = (y["lat"] - v["lat"]) * 111e3, (y["lng"] - v["lng"]) * 102e3
                    if dy * dy + dx * dx > raio * raio: continue
                    if com_cond and not (y.get("condominio") and abs(y["condominio"] / v["condominio"] - 1) <= 0.4): continue
                    out.append(pm)
        return out
    def desconto(self, v, vd):
        a, val = v.get("area") or 0, _valor_op(v, vd)
        if a < 20 or not val: return None
        md = None
        if v.get("lat") is not None and not v.get("aprox"):
            for raio, cc in ((500, True), (1000, True), (500, False)):
                if cc and not v.get("condominio"): continue
                l = self._vizinhos(v, vd, raio, cc)
                if len(l) >= 6: md = _mediana(l); break
        if md is None and v.get("bairro"):
            md = next((self.bairro[k] for k in self._chaves(v, vd) if k in self.bairro), None)
        if not md: return None
        d = 1 - val / a / md
        return None if d > 0.6 else d

def _etiquetas_op(v, vd, mercado, corte):
    tags = set()
    c = v.get("condominio") or 0
    if "janela ampla" in (v.get("pal") or []) and not v.get("jp") and 0 < c <= COND_CARA: tags.add("cara")   # espelho de etiquetas() no index.html
    d = mercado.desconto(v, vd)
    if d is not None and d >= corte: tags.add("preco")
    antigo = v.get("inicial") or v.get("velho")
    t = v.get("desde") or v.get("criado") or v.get("primeiro")
    sem_data = not v.get("criado") and not v.get("desde") and antigo
    meses = 0 if sem_data or not t else (agora().timestamp() - _ts(t)) / 86400 / 30
    # queda de 3% ou mais (igual a BAIXA_MIN no index.html)
    baixou = (((v.get("preco_anterior") or 0) > 0 and (v.get("preco") or 0) <= v["preco_anterior"] * 0.97)
              or ((v.get("total_anterior") or 0) > 0 and (v.get("total") or 0) <= v["total_anterior"] * 0.97))
    # tempo no ar: compra 3 meses; aluguel 45 dias (1,5 mês), porque aluguel parado há mais de um mês já é sinal (igual a MESES_NEG no index.html)
    if meses >= (3 if vd else 1.5) or baixou: tags.add("negociar")
    return tags

def _filtro_oport(d, itens_preset, mercado):
    """Devolve uma função v,vd → passa? para "Mostrar: Oportunidades" (etiquetas escolhidas e quantas precisa ter)."""
    ds = sorted((x for x in (mercado.desconto(v, vd) for v, vd in itens_preset) if x is not None), reverse=True)
    corte = max(0.1, ds[int(len(ds) * 0.25)]) if len(ds) >= 8 else 0.1
    quais = d.get("opTags") or ["cara", "preco", "negociar"]
    modo = d.get("opModo") or "qualquer"
    def passa(v, vd):
        n = len(_etiquetas_op(v, vd, mercado, corte) & set(quais))
        return n == len(quais) if modo == "todas" else n >= min(2, len(quais)) if modo == "duas" else n >= 1
    return passa

def enviar_alertas(alugueis, vendas):
    chave = os.environ.get("VAPID_PRIVATE", "").strip()
    pid = (carregar(CONFIG, {}).get("firebase") or {}).get("projectId")
    if not chave or not pid: return
    try:
        doc = http_json(f"https://firestore.googleapis.com/v1/projects/{pid}/databases/(default)/documents/publico/perimetro", tentativas=2)
        a = json.loads(((doc.get("fields") or {}).get("alertas") or {}).get("stringValue") or "{}")
    except Exception as e:
        log("Alertas: não consegui ler os filtros salvos:", repr(e)[:120]); return
    subs, presets, ruas = a.get("subs") or [], a.get("presets") or {}, a.get("ruas") or []
    if not subs or not presets: return
    perim = carregar(PERIM_CACHE, None) or {}
    est = carregar(ALERTAS, {}); enviado = est.setdefault("enviado", {})
    agora_ms = int(agora().timestamp() * 1000)
    linhas, novos_ids, icone = [], set(), set()
    novos_de = {}   # filtro salvo -> ids novos desde o último aviso (para somar os grupos)
    mercado = None
    for pid_, p in presets.items():
        try: d = json.loads(p.get("d") or "{}")
        except ValueError: continue
        ultimo = enviado.get(pid_)
        enviado[pid_] = agora_ms
        if ultimo is None or d.get("visao") in ("sim", "fav", "enc", "con", "sem") or d.get("soFav"):   # 1ª vez só marca a base; "só vistos/favoritos" não tem novo
            continue
        perim_sel = None
        if d.get("perim") and d.get("areas"):
            perim_sel = {"type": "FeatureCollection", "features": [f for f in perim.get("features") or [] if (f.get("properties") or {}).get("id") in d["areas"]]}
            if not perim_sel["features"]: perim_sel = None
        neg = d.get("neg") or "aluguel"
        itens = ([(v, False) for v in alugueis] if neg != "venda" else []) + ([(v, True) for v in vendas] if neg != "aluguel" else [])
        visto = p.get("visto") or 0
        desde_visto = [v for v, vd in itens if _tnovo(v) > max(visto, 1) and _passa_preset(v, d, vd, perim_sel, ruas)]
        if (d.get("visao") == "oport" or d.get("soOport")) and desde_visto:   # "Mostrar: Oportunidades": só o que tem as etiquetas escolhidas
            if mercado is None: mercado = _MercadoOp([(v, False) for v in alugueis] + [(v, True) for v in vendas])
            vd_de = {v["id"]: vd for v, vd in itens}
            passa = _filtro_oport(d, [(v, vd) for v, vd in itens if _passa_preset(v, d, vd, perim_sel, ruas)], mercado)
            desde_visto = [v for v in desde_visto if passa(v, vd_de[v["id"]])]
        icone |= {v["id"] for v in desde_visto}
        novos = [v for v in desde_visto if _tnovo(v) > ultimo]
        if novos:
            novos_de[pid_] = {v["id"] for v in novos}; novos_ids |= novos_de[pid_]
    # grupos (página: "Agrupar"): uma linha com a soma, sem repetir anúncio; o filtro que está num grupo não aparece sozinho
    no_grupo = set()
    for g in (a.get("grupos") or {}).values():
        membros = [m for m in g.get("g") or [] if m in presets]
        no_grupo |= set(membros)
        ids = set().union(*[novos_de.get(m, set()) for m in membros]) if membros else set()
        if ids:
            linhas.append(f"{g.get('nome') or 'Grupo'}: {len(ids)} novo{'s' if len(ids) > 1 else ''}")
    for pid_, ids in novos_de.items():
        if pid_ not in no_grupo:
            linhas.append(f"{presets[pid_].get('nome') or 'Filtro'}: {len(ids)} novo{'s' if len(ids) > 1 else ''}")
    for k in list(enviado):
        if k not in presets: del enviado[k]
    salvar(ALERTAS, est)
    if not novos_ids:
        log("Alertas: nenhum anúncio novo nos filtros salvos"); return
    n = len(novos_ids)
    corpo = json.dumps({"titulo": f"{n} anúncio{'s' if n > 1 else ''} novo{'s' if n > 1 else ''} nos seus filtros",
                        "texto": " · ".join(linhas), "badge": len(icone), "url": "https://amsa2diop.github.io/mapa-alugueis/"}, ensure_ascii=False)
    try:
        from pywebpush import webpush, WebPushException
    except ImportError:
        log("Alertas: pywebpush não instalado"); return
    ok = 0
    for s in subs:
        try:
            webpush(s, corpo, vapid_private_key=chave, vapid_claims={"sub": "https://amsa2diop.github.io"}, ttl=6 * 3600)
            ok += 1
        except Exception as e:
            log("Alertas: falhou um aparelho:", repr(e)[:160])
    log(f"Alertas: {n} anúncios novos ({'; '.join(linhas)}) → enviado a {ok} de {len(subs)} aparelho(s)")

# ---------- imóveis da Caixa (venda direta, venda online, licitação e leilão) ----------
# Fonte: a lista pública que a Caixa gera todo dia (planilha CSV por estado). A página de cada imóvel tem barreira
# anti-robô (Radware), então a coleta não abre: ocupação e regras de dívida ficam para a pessoa conferir no link.
CAIXA = DADOS / "caixa.json"
CAIXA_CSV = "https://venda-imoveis.caixa.gov.br/listaweb/Lista_imoveis_RJ.csv"
CAIXA_HORAS = 6
CAIXA_GEO_POR_RODADA = 80
CAIXA_CIDADES = {"RIO DE JANEIRO": "Rio de Janeiro", "NITEROI": "Niterói"}

NOMES_CX = {sem_acento(k.replace("-", " ")): v for k, v in {**NOMES_BAIRRO, **NOMES_NITEROI}.items()}

def _br_num(t):
    t = (t or "").strip().replace(".", "").replace(",", ".")
    try: return float(t)
    except ValueError: return 0.0

def _caixa_bairros():
    b = set(BAIRROS_PERIM) | {sem_acento(k.replace("-", " ")) for k in NOMES_BAIRRO} | {sem_acento(k.replace("-", " ")) for k in NOMES_NITEROI}
    return b

def coletar_caixa(t, forcar=False):
    import csv
    antigo = carregar(CAIXA, {})
    if not forcar and not (BASE / "caixa_lista").exists() and antigo.get("lido") and t - datetime.fromisoformat(antigo["lido"]) < timedelta(hours=CAIXA_HORAS):
        return
    # A Caixa recusa (403) o servidor do GitHub: a lista é baixada no PC (caixa-lista/baixar_caixa.py) e vem pelo ramo
    # "caixa", que o workflow põe em caixa_lista/. Sem essa cópia, tenta direto (funciona fora do GitHub).
    copia = BASE / "caixa_lista" / "Lista_imoveis_RJ.csv"
    if copia.exists():
        txt = copia.read_bytes().decode("latin1")
        if antigo.get("lido") and not forcar and txt[:400] == antigo.get("cabecalho", "") and antigo.get("itens"):
            return   # mesma lista que já foi lida
    else:
        r = urllib.request.urlopen(urllib.request.Request(CAIXA_CSV, headers={"User-Agent": "amsa-imoveis/1.0 (lista publica de imoveis)"}), timeout=90)
        if "perfdrive" in r.geturl() or "html" in (r.headers.get("content-type") or ""):
            log("Caixa: a lista pediu verificação anti-robô; fica a leitura anterior"); return
        txt = r.read().decode("latin1")
    linhas = txt.splitlines()
    m = re.search(r"(\d{2}/\d{2}/\d{4})", txt[:400])
    bairros_ok, cache = _caixa_bairros(), carregar(GEOCACHE, {})
    velhos = antigo.get("itens") or {}
    itens, geo_novas = {}, 0
    for x in csv.reader(linhas[2:], delimiter=";"):
        x = [c.strip() for c in x]
        if len(x) < 12 or not x[0].isdigit(): continue
        cidade = CAIXA_CIDADES.get(x[2])
        if not cidade: continue
        desc = x[9]
        tipo = desc.split(",")[0].strip()
        if tipo not in ("Apartamento", "Casa"): continue
        bairro = re.sub(r"\s*\(.*?\)", "", x[3]).strip()
        bairro = NOMES_CX.get(sem_acento(bairro), bairro.title())
        if sem_acento(bairro) not in bairros_ok: continue
        num_ = x[0]
        area = re.search(r"([\d.]+) de .rea privativa", desc); area = float(area.group(1)) if area else 0
        if area < 5:
            a2 = re.search(r"([\d.]+) de .rea total", desc); area = float(a2.group(1)) if a2 and float(a2.group(1)) >= 5 else 0
        qt = re.search(r"(\d+)\s*qto", desc); vg = re.search(r"(\d+)\s*vaga", desc)
        end = re.sub(r"\s+", " ", x[4]).strip(" ,")
        rua = re.split(r",\s*(?:apto|apt|ap|cs|casa|bl|lt|qd|unid|lote|sala)\b", end, flags=re.I)[0]
        rua = re.sub(r",?\s*N\.\s*(SN|S/N)?", lambda mm: "" if mm.group(1) else ",", rua).strip(" ,")
        rua = re.sub(r"\s*,\s*", ", ", rua)
        v = velhos.get(num_) or {}
        it = {"id": f"cx-{num_}", "fonte": "Caixa", "neg": "venda", "tipo": tipo, "anunciante": "Caixa",
              "preco": _br_num(x[5]), "avaliacao": _br_num(x[6]), "desconto": _br_num(x[7].replace(".", ",")) if x[7] else 0,
              "financia": x[8].lower().startswith("s"), "modalidade": x[10], "url": x[11],
              "aluguel": 0, "total": 0, "condominio": 0, "area": area,
              "quartos": int(qt.group(1)) if qt else 0, "vagas": int(vg.group(1)) if vg else 0,
              "bairro": bairro.title(), "cidade": cidade, "endereco": rua.title(), "end_completo": end.title(),
              "fotos": [f"https://venda-imoveis.caixa.gov.br/fotos/F{num_}21.jpg"],
              "titulo": f"{tipo} · {x[10]}", "descricao": desc,
              "primeiro": v.get("primeiro") or iso(t), "inicial": v.get("inicial", not velhos)}
        if v.get("preco") and v["preco"] != it["preco"]: it["preco_anterior"] = v["preco"]
        elif v.get("preco_anterior"): it["preco_anterior"] = v["preco_anterior"]
        # localização: a rua com número; senão o centro do bairro (aproximado)
        if v.get("lat") is not None and v.get("geo_end") == rua:
            it.update(lat=v["lat"], lng=v["lng"], aprox=v.get("aprox", True), geo_end=rua)
        else:
            chave = f"{sem_acento(rua + ', ' + it['bairro'])}|{sem_acento(cidade)}"
            if chave not in cache and geo_novas < CAIXA_GEO_POR_RODADA:
                geo_novas += 1; geocodificar(f"{rua}, {it['bairro']}", cidade, cache)
            ponto, centro = cache.get(chave), geocodificar(it["bairro"], cidade, cache)
            if ponto and centro and abs(ponto[0] - centro[0]) < 0.03 and abs(ponto[1] - centro[1]) < 0.03:
                it.update(lat=ponto[0], lng=ponto[1], aprox=False, geo_end=rua)
            elif centro:
                dy, dx = _jitter(it["id"])
                it.update(lat=centro[0] + dy, lng=centro[1] + dx, aprox=True, geo_end=rua if chave in cache else None)
        itens[num_] = it
    salvar(GEOCACHE, cache)
    if not itens and velhos:
        log("Caixa: lista veio vazia; mantenho a anterior"); return
    from collections import Counter
    salvar(CAIXA, {"lido": iso(t), "gerada": m.group(1) if m else "", "cabecalho": txt[:400], "inicial": not velhos, "itens": itens})
    log(f"Caixa: {len(itens)} imóveis nos bairros da busca ({geo_novas} endereços novos no mapa);", dict(Counter(i["modalidade"] for i in itens.values())))

def gerar_caixa(perim, t):
    d = carregar(CAIXA, {})
    cv = ["id", "fonte", "url", "lat", "lng", "aprox", "neg", "inicial", "preco", "preco_anterior", "avaliacao", "desconto", "financia", "modalidade",
          "area", "quartos", "vagas", "bairro", "cidade", "endereco", "end_completo", "titulo", "descricao", "fotos", "primeiro", "tipo", "anunciante"]
    saida, itens = [], [dict(v) for v in (d.get("itens") or {}).values()]
    cn = carregar(BASE / "caixa_notas.json", {})   # leitura manual das matrículas (sem nomes de pessoas)
    notas, lido_notas = cn.get("notas") or {}, cn.get("lido", "")
    try:
        corrigir_ruas(itens)   # a Caixa escreve "R Padre Anchieta": o ponto do bairro vai para a rua certa
    except Exception as e:
        log("Ruas (Caixa): falhou:", repr(e)[:150])
    for v in itens:
        if v.get("lat") is not None and perim and not no_escopo(v) and not no_perimetro(v["lat"], v["lng"], perim, 300 if not v.get("aprox") else 900): continue
        e = {k: v[k] for k in cv if v.get(k) not in (None, "", [])}
        n = notas.get(str(v.get("id", ""))[3:])
        if n: e["nota_mat"] = dict(n, lido=lido_notas)
        saida.append(e)
    (SITE / "caixa.json").write_text(json.dumps({"gerado": iso(t), "lista_caixa": d.get("gerada", ""), "anuncios": saida},
                                                 ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    log(f"Caixa no site: {len(saida)} imóveis dentro do perímetro")

# ---------- leilões de vários leiloeiros, no catálogo aberto da Cataldo Siston ----------
# O robots.txt do site libera /api/imoveis. Lido no máximo duas vezes por dia (a lista deles muda devagar).
# Não entram a descrição nem o número do processo: podem ter nome de pessoas, e o mapa é público.
CATALDO = "https://leilaodeimoveis-cataldosiston.com"
LEILAO = DADOS / "leilao.json"

_PARTE = re.compile(r"(?:fra[cç][aã]o ideal|parte ideal|fra[cç][aã]o|cota)\s+(?:de\s+|correspondente a\s+)?(\d{1,2}\s*/\s*\d{1,2}|\d{1,2}(?:,\d+)?\s*%|metade)\s*(?:\([^)]*\)\s*)?d[oa]\s+(?:apartamento|apto|im[óo]vel|casa|bem)"
                    r"|\b(\d{1,2}(?:,\d+)?\s*%|metade|1/2)\s*(?:\([^)]*\)\s*)?d[oa]\s+(?:apartamento|apto|im[óo]vel|casa)\b", re.I)

def _parte(i):
    """Leilão de só um pedaço (1/5, 50%) do imóvel. "Fração ideal do terreno", que todo apartamento tem, não conta."""
    m = _PARTE.search(f"{i.get('titulo_propriedade') or ''}. {i.get('descricao') or ''}")
    return (m.group(1) or m.group(2)).replace(" ", "") if m else None

def _ler_leiloes():
    itens = []
    for cidade in ("Rio de Janeiro", "Niterói"):
        pagina, total = 1, 1
        while pagina <= min(total, 80):
            q = urllib.parse.urlencode({"estado": "RJ", "cidade": cidade, "page": pagina, "size": 40})
            r = http_json(f"{CATALDO}/api/imoveis?{q}", {"User-Agent": "amsa-imoveis/1.0 (busca pessoal de imoveis)"})
            total = r["total_pages"]
            if pagina == 1:
                log(f"Leilões (Cataldo): {cidade}: o site respondeu {r.get('total')} imóveis em {total} páginas")
            pagina += 1
            for i in r["items"]:
                if i.get("tipo_propriedade") not in ("Apartamento", "Casa") or not i.get("is_active") or i.get("is_forced_inactive"):
                    continue
                itens.append({k: i.get(k) for k in ("id", "cidade", "bairro", "endereco", "tipo_propriedade", "tipo_leilao", "leiloeiro_nome",
                                                     "area_privativa", "area_total", "numero_quartos", "numero_garagens", "valor_avaliacao", "leilao1", "leilao2",
                                                     "data_leilao1", "data_leilao2", "imagem", "url_edital", "href", "created_at")} | {"parte": _parte(i)})
            time.sleep(1)
    return itens

def gerar_leilao(perim, t):
    d = carregar(LEILAO, {})
    if d.get("v") != 2 or not d.get("lido") or t - datetime.fromisoformat(d["lido"]) > timedelta(hours=12):
        try:
            novos = _ler_leiloes()
            if novos:
                d = {"v": 2, "lido": iso(t), "itens": novos}; salvar(LEILAO, d)
        except Exception as e:
            log("Leilões (Cataldo): não consegui ler; mantenho a lista anterior:", repr(e)[:150])
    hoje = t.strftime("%Y-%m-%d")
    cache, novas, saida, vistos = carregar(GEOCACHE, {}), 0, [], set()
    if not d.get("itens"):
        return   # nunca leu a lista: não publica um arquivo vazio por cima do que está no ar
    for i in sorted(d["itens"], key=lambda i: str(i.get("data_leilao1") or "")):
        datas = [(str(i.get(f"data_leilao{n}") or "")[:10], num(i.get(f"leilao{n}"))) for n in (1, 2)]
        prox = next(((dt, v) for dt, v in datas if dt >= hoje and v), None)   # a próxima praça, com o lance mínimo dela
        if i.get("parte"):
            continue   # leilão de só uma fração do imóvel não serve para morar
        if not prox or not i.get("bairro") or not i.get("href"):
            continue
        cidade, bairro = i["cidade"], i["bairro"]
        v = {"bairro": bairro, "cidade": cidade}
        if not (no_escopo(v) or sem_acento(bairro).replace("-", " ") in BAIRROS_PERIM):
            continue
        rua = re.split(r"\s*(?:,| - |\(|\bn[º°.]|\bapto?\b|\bapartamento\b|\bbloco\b)", i.get("endereco") or "", flags=re.I)[0].strip()
        nrua = re.search(r"(?:,\s*(?:n[º°.]\s*)?|\bn[º°.]\s*)(\d+)", i.get("endereco") or "", re.I)
        end = f"{rua} {nrua.group(1)}" if rua and nrua else rua
        chave_dup = (sem_acento(i.get("endereco") or "").lower(), i.get("area_total"), prox[1])   # o mesmo imóvel vem de mais de um site ou em mais de uma data
        if chave_dup in vistos:
            continue
        vistos.add(chave_dup)
        ponto = None
        if end:
            chave = f"{sem_acento(end + ', ' + bairro)}|{sem_acento(cidade)}"
            if chave not in cache and novas < 120:
                novas += 1; geocodificar(f"{end}, {bairro}", cidade, cache)
            ponto = cache.get(chave)
        centro = geocodificar(bairro, cidade, cache)
        perto = ponto and centro and abs(ponto[0] - centro[0]) < 0.03 and abs(ponto[1] - centro[1]) < 0.03
        ident = f"lei-{i['id']}"
        if perto:
            lat, lng, aprox = ponto[0], ponto[1], False
        elif centro:
            dy, dx = _jitter(ident); lat, lng, aprox = centro[0] + dy, centro[1] + dx, True
        else:
            continue
        v.update(lat=lat, lng=lng, aprox=aprox)
        if not na_area(v, perim):
            continue
        aval = num(i.get("valor_avaliacao"))
        area = num(i.get("area_privativa")) or num(i.get("area_total"))
        e = {"id": ident, "fonte": "Leilão", "neg": "venda", "tipo": i["tipo_propriedade"], "url": CATALDO + i["href"],
             "lat": round(lat, 6), "lng": round(lng, 6), "aprox": aprox, "preco": prox[1], "data_leilao": prox[0], "avaliacao": aval or None,
             "desconto": round(100 * (1 - prox[1] / aval)) if aval and aval > prox[1] else None,
             "modalidade": "Judicial" if "judicial" == str(i.get("tipo_leilao") or "").lower() else "Extrajudicial",
             "area": area if area and area < 1000 else None, "quartos": int(num(i.get("numero_quartos")) or 0) or None,
             "vagas": int(num(i.get("numero_garagens")) or 0) or None, "bairro": bairro, "cidade": cidade, "endereco": end or None,
             "titulo": f"{i['tipo_propriedade']} em leilão em {bairro}", "anunciante": i.get("leiloeiro_nome"),
             "fotos": [i["imagem"]] if str(i.get("imagem") or "").startswith("http") else None,
             "edital": i.get("url_edital") if str(i.get("url_edital") or "").startswith("http") else None,
             "parte": i.get("parte"),
             "primeiro": str(i.get("created_at") or iso(t))[:19] + "+00:00", "inicial": False}
        dt2, v2 = datas[1]
        if dt2 > prox[0] and v2 and v2 < prox[1]:   # a 2ª praça costuma sair bem mais barata
            e.update(data2=dt2, lance2=v2)
        saida.append({k: x for k, x in e.items() if x not in (None, "")})
    salvar(GEOCACHE, cache)
    (SITE / "leilao.json").write_text(json.dumps({"gerado": iso(t), "lido": d.get("lido", ""), "anuncios": saida},
                                                  ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    log(f"Leilões no site: {len(saida)} dentro do perímetro ({novas} endereços novos no mapa)")

def gerar_fora_site(perim, t):
    """site/fora.json: anúncios que saíram do ar (aluguel e venda) com fotos e dados, para a página mostrar esmaecidos.
    A página só baixa quando a pessoa liga "Mostrar fora do ar" ou abre os Favoritos."""
    saida, DESC = [], 300
    for k, e in carregar(FORA, {}).items():
        v = e.get("it") or {}
        try:
            if not _vale_guardar(v, perim):
                continue
        except Exception:
            continue
        venda = v.get("neg") == "venda"
        chaves = ["id", "fonte", "url", "lat", "lng", "aprox", "condominio", "iptu", "area", "quartos", "banheiros", "vagas", "bairro", "cidade",
                  "endereco", "titulo", "primeiro", "anunciante", "tipo", "tel", "zap", "preco", "preco_anterior"] if venda else \
                 ["id", "fonte", "url", "lat", "lng", "aprox", "aluguel", "condominio", "iptu", "total", "area", "quartos", "banheiros", "vagas",
                  "bairro", "cidade", "endereco", "titulo", "primeiro", "anunciante", "tipo", "tel", "zap", "total_anterior"]
        x = {c: v[c] for c in chaves if v.get(c) not in (None, "", False, [])}
        x["fotos"] = (v.get("fotos") or [])[:4]
        d = re.sub(r"\s+\n", "\n", (v.get("descricao") or "")).strip()
        if d: x["desc"] = d[:DESC]
        x["neg"] = "venda" if venda else "aluguel"
        x["fora"] = e["fora"]
        if e.get("nv") == "incerto": x["incerto"] = 1
        saida.append(x)
    (SITE / "fora.json").write_text(json.dumps({"gerado": iso(t), "anuncios": saida}, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    log(f"Fora do ar no site: {len(saida)}")
    return len(saida)

CORTE_VENDA = 500000

def gerar_site(estado, meta):
    t = agora()
    lim_olx = t - timedelta(hours=OLX_VALIDADE_HORAS)
    perim = ler_perimetro()
    def entra(v):
        if v["fonte"] in ("OLX", "Imovelweb", "Loft") and datetime.fromisoformat(v["visto"]) < lim_olx:   # leitura velha demais: não mostra
            return False
        if not passa_filtro(v):  # regras novas valem também para o que já estava guardado
            return False
        return na_area(v, perim)   # bairro escolhido, ou dentro de uma área desenhada (sem endereço: bairro do perímetro)
    ativos = {k for k, v in estado.items() if entra(v)}
    lista = [dict(estado[k]) for k in ativos]
    try:
        ligar_reanuncios(lista, estado, ativos)
    except Exception as e:
        log("Re-anúncios: falhou:", repr(e)[:150])
    for v in lista:
        v["iptu"] = iptu_do_mes(v)
    venda_guardada = carregar(VENDA, {})
    preencher_contatos(lista, [v for v in venda_guardada.values() if isinstance(v, dict)])
    lista = agrupar_repetidos(lista)
    marcar_palavras(lista)
    somar_iptu(lista)
    try:
        ruas_do_texto(lista)
        corrigir_ruas(lista)
    except Exception as e:
        log("Ruas: falhou:", repr(e)[:150])
    campos = ["id", "fonte", "url", "lat", "lng", "aprox", "aluguel", "condominio", "iptu", "total", "area",
              "quartos", "banheiros", "vagas", "bairro", "cidade", "endereco", "fotos", "titulo", "primeiro",
              "criado", "inicial", "total_anterior", "mobiliado", "anunciante", "tambem", "tipo", "video", "antes", "tel", "zap",
              "iguais", "desde", "velho", "em_breve", "pal", "jp", "via"]
    FOTOS_SITE, DESC_SITE, FOTOS_VENDA = 4, 180, 30
    import hashlib, shutil
    det_dir = SITE / "det"
    shutil.rmtree(det_dir, ignore_errors=True)
    det_dir.mkdir(parents=True, exist_ok=True)
    pedacos = {}
    enxuto = []
    busca = {}   # id -> texto inteiro (sem acento) para o campo de busca da página
    def texto_busca(v):
        t = " ".join(str(v.get(k) or "") for k in ("endereco", "bairro", "cidade", "titulo", "anunciante")) + " " + (v.get("descricao") or "")[:4000]
        return re.sub(r"[^a-z0-9]+", " ", sem_acento(t).lower()).strip()
    for v in lista:
        e = {k: v[k] for k in campos if v.get(k) not in (None, "", False, [])}
        fotos, desc = v.get("fotos") or [], re.sub(r"\s+\n", "\n", (v.get("descricao") or "")).strip()
        extra = {}
        if len(fotos) > FOTOS_SITE:
            e["fotos"], e["nf"] = fotos[:FOTOS_SITE], len(fotos)
            extra["fotos"] = fotos
        if desc:
            e["desc"] = desc[:DESC_SITE]
            if len(desc) > DESC_SITE:
                e["desc_mais"] = 1
                extra["descricao"] = desc[:4000]
        if not e.get("tel"):
            tt = tel_do_texto(desc + " " + (v.get("titulo") or ""))
            if tt:
                e["tel"] = tt
        if extra:
            n = int(hashlib.md5(v["id"].encode()).hexdigest(), 16) % 64
            pedacos.setdefault(n, {})[v["id"]] = extra
        enxuto.append(e)
        busca[v["id"]] = texto_busca(v)
    for n, conteudo in pedacos.items():
        (det_dir / f"{n}.json").write_text(json.dumps(conteudo, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    log(f"Repetidos entre sites juntados: {sum(len(v.get('tambem', [])) for v in lista)}")
    cv = ["id", "fonte", "url", "lat", "lng", "aprox", "neg", "preco", "preco_anterior", "condominio", "iptu", "area", "quartos",
          "banheiros", "vagas", "bairro", "cidade", "endereco", "titulo", "primeiro", "criado", "inicial", "anunciante", "tipo", "tel", "zap", "tambem",
          "iguais", "desde", "velho", "pal", "jp", "via"]
    venda, brutos_v = [], []  # arquivo à parte: a página só baixa quando a pessoa escolhe Venda ou Ambos
    for v in venda_guardada.values():
        if not isinstance(v, dict): continue
        if sem_acento(v.get("cidade")) not in CIDADES_OK or not v.get("preco"): continue
        if not na_area(v, perim): continue   # como no aluguel
        brutos_v.append(dict(v))
    try:
        ruas_do_texto(brutos_v)
        corrigir_ruas(brutos_v, 60)
    except Exception as e:
        log("Ruas (venda): falhou:", repr(e)[:150])
    n_antes = len(brutos_v)
    for v in brutos_v:
        v["iptu"] = iptu_do_mes(v)
    # como no aluguel: o arquivo principal leva 4 fotos e o começo da descrição; o resto fica em detv/<n>.json
    # (pasta própria e 256 pedaços, porque a venda tem muito mais anúncios; até FOTOS_VENDA fotos por anúncio)
    pedacos_v = {}
    vendas_g = agrupar_venda(brutos_v)
    marcar_palavras(vendas_g)
    try:
        (SITE / "sites_novos.json").write_text(json.dumps({"gerado": iso(t), "links": novos_por_link(lista, vendas_g)}, separators=(",", ":")), encoding="utf-8")
    except Exception as e:
        log("Sites (novos por link): falhou:", repr(e)[:150])
    try:
        gerar_caixa(perim, t)
    except Exception as e:
        log("Caixa (site): falhou:", repr(e)[:150])
    try:
        gerar_leilao(perim, t)
    except Exception as e:
        log("Leilões (site): falhou:", repr(e)[:150])
    try:
        enviar_alertas(lista, vendas_g)
    except Exception as e:
        log("Alertas: falhou:", repr(e)[:150])
    for v in vendas_g:
        e = {k: v[k] for k in cv if v.get(k) not in (None, "", False, [])}
        fotos, desc = (v.get("fotos") or [])[:FOTOS_VENDA], re.sub(r"\s+\n", "\n", (v.get("descricao") or "")).strip()
        na_lista = FOTOS_SITE if (e.get("preco") or 0) <= CORTE_VENDA else 1
        e["fotos"] = fotos[:na_lista]
        extra = {}
        if len(fotos) > na_lista:
            e["nf"] = len(fotos)
            extra["fotos"] = fotos
        if desc:
            e["desc"] = desc[:DESC_SITE]
            if len(desc) > DESC_SITE:
                e["desc_mais"] = 1
                extra["descricao"] = desc[:4000]
        if not e.get("tel"):
            tt = tel_do_texto(desc + " " + (v.get("titulo") or ""))
            if tt: e["tel"] = tt
        if extra:
            n = int(hashlib.md5(v["id"].encode()).hexdigest(), 16) % 256
            pedacos_v.setdefault(n, {})[v["id"]] = extra
        venda.append(e)
        busca[v["id"]] = texto_busca(v)
    detv = SITE / "detv"
    shutil.rmtree(detv, ignore_errors=True)
    detv.mkdir(parents=True, exist_ok=True)
    for n, conteudo in pedacos_v.items():
        (detv / f"{n}.json").write_text(json.dumps(conteudo, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    log(f"Venda: {n_antes} anúncios, {n_antes - len(venda)} repetidos juntados")
    # o app abre só a parte até CORTE_VENDA; o resto vem quando um filtro ou favorito pede preço maior.
    # "comp" são os números dos mais caros, para a comparação por m² com os vizinhos não mudar sem eles
    caros = [e for e in venda if (e.get("preco") or 0) > CORTE_VENDA]
    comp = [[e.get(k) for k in ("lat", "lng", "area", "preco", "condominio", "bairro", "cidade", "tipo", "aprox")] for e in caros if e.get("area")]
    for nome, conteudo in (("venda.json", {"gerado": iso(t), "corte": CORTE_VENDA, "comp": comp,
                                           "anuncios": [e for e in venda if (e.get("preco") or 0) <= CORTE_VENDA]}),
                           ("venda_mais.json", {"gerado": iso(t), "anuncios": caros})):
        (SITE / nome).write_text(json.dumps(conteudo, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    log(f"Venda no site: {len(venda)}")
    SITE.mkdir(exist_ok=True)
    try:
        n_fora = gerar_fora_site(perim, t)
    except Exception as e:
        n_fora = 0; log("Fora do ar (site): falhou:", repr(e)[:150])
    (SITE / "busca.json").write_text(json.dumps(busca, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    # o que a coleta cobre, para a página explicar a quem chega (amigos usam o mapa sem saber do perímetro)
    cobertura = {"areas": [], "bairros": {}}
    try:
        from collections import Counter
        for f in (perim or {}).get("features") or []:
            g = f.get("geometry") or {}
            polis = [g["coordinates"]] if g.get("type") == "Polygon" else g.get("coordinates", []) if g.get("type") == "MultiPolygon" else []
            for poli in polis:
                cobertura["areas"].append([[round(y, 4), round(x, 4)] for x, y in poli[0]])
        cont = Counter((CIDADE_NOME.get("niteroi") if sem_acento(v.get("cidade")) == "niteroi" else "Rio de Janeiro", (v.get("bairro") or "").strip())
                       for v in list(lista) + list(brutos_v) if v.get("bairro") and sem_acento(v.get("cidade")) in CIDADES_OK)
        for cid, l in ESCOPO_BAIRROS.items():   # os escolhidos, inteiros
            nomes = NOMES_BAIRRO if cid == "rio-de-janeiro" else NOMES_NITEROI
            cobertura["bairros"][CIDADE_NOME[cid]] = [nomes.get(b) or b.replace("-", " ").title() for b in l]
        escolhidos = {(CIDADE_NOME[c], _bkey(b.replace("-", " "))) for c, l in ESCOPO_BAIRROS.items() for b in l}
        vistos = set()
        for (cid, b), n in cont.most_common():   # outros que entram pelas áreas desenhadas
            k = (cid, _bkey(b))
            if n >= 30 and k not in escolhidos and k not in vistos:   # menos que isso é ponto de borda ou bairro escrito errado
                vistos.add(k); cobertura.setdefault("extras", {}).setdefault(cid, []).append(b)
    except Exception as e:
        log("Cobertura: falhou:", repr(e)[:150])
    payload = {"gerado": iso(t), "perimetro_t": PERIM_T, "cobertura": cobertura, "filtros": {"total_max": TOTAL_MAX, "area_min": AREA_MIN},
               "margens": {"exato": MARGEM_EXATO, "aprox": MARGEM_APROX, "padrao": MARGEM_APROX_PADRAO},
               "fontes": meta.get("fontes", {}), "n_fora": n_fora, "anuncios": enxuto, "bancarios": meta.get("bancarios") or []}
    (SITE / "dados.json").write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    import shutil
    shutil.copyfile(PERIM_PADRAO, SITE / "perimetro_padrao.json")
    cfg = carregar(CONFIG, {})
    (SITE / "config.json").write_text(json.dumps({"firebase": cfg.get("firebase")}), encoding="utf-8")
    old = SITE / "dados.js"
    if old.exists():
        old.unlink()
    log(f"Site atualizado: {len(enxuto)} anúncios dentro do perímetro (de {len(estado)} coletados)")

# ---------------- publicação no GitHub Pages ----------------
PUBLICAR = BASE / "publicar"

def git(*args):
    import subprocess
    r = subprocess.run(["git", *args], cwd=PUBLICAR, capture_output=True, text=True, encoding="utf-8",
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {r.stderr.strip()[:300]}")
    return r.stdout

def publicar():
    import shutil
    if not (PUBLICAR / ".git").exists():
        log("Publicação: pasta publicar/ não configurada; pulando")
        return
    if os.environ.get("GITHUB_ACTIONS"):
        # a coleta dura horas: a página é relida do ramo coletor na hora de publicar, senão uma
        # rodada que começou antes de uma mudança no site devolve a versão velha por cima
        import subprocess
        try:
            for cmd in (["fetch", "-q", "--depth", "1", "origin", "coletor"],
                        ["checkout", "FETCH_HEAD", "--", "site/index.html", "site/sw.js", "site/camada.bin", "site/muse.bin"]):
                subprocess.run(["git", *cmd], cwd=SITE.parent, check=True, capture_output=True, timeout=120)
        except Exception as e:
            log("Publicação: não consegui reler a página atual:", repr(e)[:200])
    for nome in ("index.html", "dados.json", "venda.json", "venda_mais.json", "config.json", "perimetro_padrao.json", "busca.json", "sites_novos.json", "caixa.json", "fora.json", "camada.bin", "muse.bin", "leilao.json",
                 "sw.js", "manifest.json", "icone-180.png", "icone-192.png", "icone-512.png"):
        if (SITE / nome).exists():
            shutil.copyfile(SITE / nome, PUBLICAR / nome)
    for pasta in ("det", "detv"):
        shutil.rmtree(PUBLICAR / pasta, ignore_errors=True)
        if (SITE / pasta).exists():
            shutil.copytree(SITE / pasta, PUBLICAR / pasta)
    (PUBLICAR / ".nojekyll").touch()
    git("add", "-A")
    if not git("status", "--porcelain").strip():
        log("Publicação: nada mudou")
        return
    # um único commit sempre (amend + force) para o repositório não crescer a cada hora
    tem_commit = bool(git("rev-list", "--all", "--max-count=1").strip())
    if tem_commit:
        git("commit", "-q", "--amend", "-m", "dados atualizados")
    else:
        git("commit", "-q", "-m", "dados atualizados")
    git("push", "-q", "--force", "origin", "HEAD:gh-pages")
    log("Publicação: enviado ao GitHub Pages")

def _slug(txt):
    return re.sub(r"[^a-z0-9]+", "-", sem_acento(txt)).strip("-")

def bairros_do_perimetro(estado):
    """Bairros (slug) que têm anúncios com coordenada exata dentro de qualquer área desenhada
    (ligada ou desligada), somados à lista fixa. Assim, ampliar a área leva a busca junto."""
    perim = ler_perimetro()
    cont = {}
    for v in estado.values():
        if v.get("lat") is None or v.get("aprox") or not v.get("bairro") or v["fonte"] not in ("VivaReal", "QuintoAndar"):
            continue
        if not no_perimetro(v["lat"], v["lng"], perim):
            continue
        cid = "niteroi" if sem_acento(v.get("cidade")) == "niteroi" else "rio-de-janeiro"
        k = (cid, _slug(v["bairro"]))
        cont[k] = cont.get(k, 0) + 1
    out = {k: set(v) for k, v in BAIRROS_BUSCA_FIXOS.items()}
    for (cid, b), n in cont.items():
        if n >= 2:
            out.setdefault(cid, set()).add(b)
    return {k: sorted(v) for k, v in out.items()}

def main():
    t = agora()
    estado = carregar(ESTADO, {})
    estado_antes = {k: {c: v.get(c) for c in ("fonte", "tipo", "quartos", "area", "condominio", "aluguel", "bairro",
                                              "lat", "lng", "aprox", "primeiro", "antes")} for k, v in estado.items()}
    meta = carregar(META, {"fontes": {}})
    fontes = meta.setdefault("fontes", {})

    def registra(nome, ok, n=None, obs=""):
        f = fontes.setdefault(nome, {})
        f["tentativa"] = iso(t)
        f["ok"] = ok
        if ok:
            f["sucesso"] = iso(t)
            f["qtd"] = n
        f["obs"] = obs

    # QuintoAndar
    try:
        n = mesclar(estado, coletar_quintoandar(), t, fonte_completa="QuintoAndar")
        registra("QuintoAndar", True, n)
    except Exception as e:
        log("QuintoAndar falhou:", repr(e)); registra("QuintoAndar", False, obs=str(e)[:200])

    # VivaReal
    try:
        ult = fontes.get("VivaReal", {}).get("completo")
        completo = not ult or t - datetime.fromisoformat(ult) > timedelta(hours=FULL_SWEEP_HORAS) or "--completo" in sys.argv
        if completo:
            mesclar(estado, coletar_vivareal_completo(), t, fonte_completa="VivaReal")
        else:
            mesclar(estado, coletar_vivareal_novos({k for k in estado if k.startswith("vr-")}), t)
        n = sum(1 for v in estado.values() if v["fonte"] == "VivaReal")
        registra("VivaReal", True, n, "varredura completa" if completo else "só novos")
        if completo:
            fontes["VivaReal"]["completo"] = iso(t)
    except Exception as e:
        log("VivaReal falhou:", repr(e)); registra("VivaReal", False, obs=str(e)[:200])

    # OLX
    if "--sem-olx" not in sys.argv:
        try:
            ult = fontes.get("OLX", {}).get("varredura")
            varredura = (not ult or t - datetime.fromisoformat(ult) > timedelta(hours=OLX_VARREDURA_HORAS)
                         or "--completo" in sys.argv)
            with _prazo(OLX_TEMPO + 8 * 60, "OLX"):
                itens, bloqueado = coletar_olx(varredura, frozenset(k for k, v in estado.items() if v.get("det")))
            if itens is None:
                registra("OLX", False, obs="bloqueado pelo site nesta rodada" if bloqueado else "nenhum anúncio lido")
            else:
                mesclar(estado, itens, t)
                n = sum(1 for v in estado.values() if v["fonte"] == "OLX")
                registra("OLX", True, n, ("varredura parcial (bloqueado no meio)" if bloqueado else "varredura completa")
                         if varredura else "só novos")
                if varredura and not bloqueado:
                    fontes["OLX"]["varredura"] = iso(t)
        except Exception as e:
            log("OLX falhou:", repr(e)); registra("OLX", False, obs=str(e)[:200])

    # bairros a buscar nas fontes por bairro (Chaves na Mão, Imovelweb) = os que caem no perímetro desenhado
    try:
        global BAIRROS_BUSCA, BAIRROS_PERIM
        BAIRROS_BUSCA = bairros_do_perimetro(estado)
        BAIRROS_PERIM = {sem_acento(b.replace("-", " ")) for bs in BAIRROS_BUSCA.values() for b in bs}
        log("Bairros buscados:", {k: len(v) for k, v in BAIRROS_BUSCA.items()})
    except Exception as e:
        log("Bairros do perímetro: falhou, uso a lista fixa:", repr(e)[:120])

    # Chaves na Mão: lê todos os bairros do perímetro a cada hora (volume pequeno)
    try:
        n = mesclar(estado, coletar_chavesnamao(), t, fonte_completa="Chaves na Mão")
        registra("Chaves na Mão", True, n)
    except Exception as e:
        log("Chaves na Mão falhou:", repr(e)); registra("Chaves na Mão", False, obs=str(e)[:200])

    # Imobiliárias com site próprio (Niterói: Kenlo e Self Spin; Rio: Grande Tijuca e Zona Sul): a cada 6 h
    ult = fontes.get("Imobiliárias", {}).get("sucesso")
    # o PC enviou leitura nova das imobiliárias Midas: roda já, sem esperar as 6 h
    import hashlib
    pc_hash = hashlib.md5(IMOBPC.read_bytes()).hexdigest() if IMOBPC.exists() else ""
    pc_novo = bool(pc_hash) and pc_hash != meta.get("imobpc")
    if (not ult or t - datetime.fromisoformat(ult) > timedelta(hours=KENLO_HORAS) or "--completo" in sys.argv
            or "--imob-tudo" in sys.argv or pc_novo):
        meta["imobpc"] = pc_hash
        try:
            itens, falhas = coletar_imobiliarias()
            try:
                itens += coletar_selfspin()
            except Exception as e:
                falhas.append("Self Spin"); log("Self Spin falhou:", repr(e)[:150])
            try:
                try:
                    bl = bairros_do_perimetro(estado)
                except Exception:
                    bl = None
                itens += coletar_lopes("aluguel", bl)
            except Exception as e:
                falhas.append("Lopes"); log("Lopes aluguel falhou:", repr(e)[:150])
            # Rio: um site fora do ar não tira nada do mapa (os anúncios dele ficam guardados)
            falhas_rio, rio_ok = [], False
            try:
                falhas_rio = atualizar_imob_rio("--imob-tudo" in sys.argv)
                itens += itens_imob_rio(False)
                atualizar_venda_imob_rio(t)
                rio_ok = True
            except Exception as e:
                falhas_rio = ["Rio"]; log("Imobiliárias Rio falhou:", repr(e)[:200])
            mesclar(estado, itens, t, fonte_completa="Imobiliárias" if rio_ok and not falhas else None)
            n = sum(1 for v in estado.values() if v["fonte"] == "Imobiliárias")
            falhas += falhas_rio
            registra("Imobiliárias", True, n, ("sem resposta: " + ", ".join(falhas)) if falhas else "")
        except Exception as e:
            log("Imobiliárias falhou:", repr(e)); registra("Imobiliárias", False, obs=str(e)[:200])

    # Loft: FORA desde 06/12/2026. O site passou a responder 403 ao coletor (no GitHub e no PC) e o robots.txt
    # proíbe "?pagina=" (a busca só traz a 1ª página sem isso). Não contornar. Os anúncios antigos somem em 3 dias.
    ult = fontes.get("Loft", {}).get("sucesso")
    if False and (not ult or t - datetime.fromisoformat(ult) > timedelta(hours=LOFT_HORAS) or "--completo" in sys.argv):
        try:
            n = mesclar(estado, coletar_loft(), t, fonte_completa="Loft")
            registra("Loft", True, n)
        except Exception as e:
            log("Loft falhou:", repr(e)); registra("Loft", False, obs=str(e)[:200])

    # Imovelweb: uma varredura por dia (bloqueia robôs; melhor esforço)
    if "--sem-imovelweb" not in sys.argv:
        ult = fontes.get("Imovelweb", {}).get("varredura")
        if not ult or t - datetime.fromisoformat(ult) > timedelta(hours=24) or "--completo" in sys.argv:
            try:
                with _prazo(15 * 60, "Imovelweb"):
                    itens, bloqueado = coletar_imovelweb()
                if itens is None:
                    registra("Imovelweb", False, obs="bloqueado pelo site" if bloqueado else "nenhum anúncio lido")
                else:
                    mesclar(estado, itens, t, fonte_completa=None if bloqueado else "Imovelweb")
                    n = sum(1 for v in estado.values() if v["fonte"] == "Imovelweb")
                    registra("Imovelweb", True, n, "varredura parcial" if bloqueado else "varredura completa")
                    if not bloqueado:
                        fontes["Imovelweb"]["varredura"] = iso(t)
            except Exception as e:
                log("Imovelweb falhou:", repr(e)); registra("Imovelweb", False, obs=str(e)[:200])

    partes = range(VENDA_PARTES) if ("--venda" in sys.argv or "--completo" in sys.argv) else [meta.get("venda_parte", 0) % VENDA_PARTES]
    venda_atual = None
    for parte in partes:   # uma parte por rodada; --venda faz todas
        try:
            v = coletar_venda(estado, t, parte)
            if v:
                venda_atual = v
                salvar(VENDA, v); meta["venda_t"] = iso(t)
        except Exception as e:
            log("Venda falhou:", repr(e)[:200])
    meta["venda_parte"] = (meta.get("venda_parte", 0) + 1) % VENDA_PARTES
    try:   # o que sumiu da busca (aluguel e venda): confere o link; no ar continua, fora do ar vai para fora.json
        vd = venda_atual if venda_atual is not None else carregar(VENDA, {})
        n_aus = sum(1 for d in (estado, vd) for x in d.values() if isinstance(x, dict) and x.get("ausente"))
        if n_aus:
            reverificar_ausentes(estado, vd, t)
            salvar(VENDA, vd)
    except Exception as e:
        log("Reverificação de links falhou:", repr(e)[:200])
    try:
        registrar_sumidos(estado_antes, estado, t)
    except Exception as e:
        log("Registro de sumidos falhou:", repr(e)[:150])
    try:
        coletar_caixa(t, forcar="--caixa" in sys.argv)
    except Exception as e:
        log("Caixa falhou:", repr(e)[:200])
    ler_bancarios(meta, t)
    salvar(ESTADO, estado)
    salvar(META, meta)
    gerar_site(estado, meta)
    if "--sem-publicar" not in sys.argv:
        try:
            publicar()
        except Exception as e:
            log("Publicação falhou:", repr(e)[:300])

TRAVA = DADOS / "coleta.lock"

class Trava:
    """Arquivo-trava: a coleta horária e o recálculo do vigia não escrevem ao mesmo tempo."""
    def __init__(self, espera_max=3600):
        self.espera_max = espera_max
    def __enter__(self):
        ini = time.time()
        DADOS.mkdir(exist_ok=True)
        while True:
            try:
                fd = os.open(TRAVA, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, str(os.getpid()).encode())
                os.close(fd)
                return self
            except FileExistsError:
                try:  # trava esquecida por um processo que morreu
                    if time.time() - TRAVA.stat().st_mtime > 3 * 3600:
                        TRAVA.unlink()
                        continue
                except FileNotFoundError:
                    continue
                if time.time() - ini > self.espera_max:
                    raise TimeoutError("coleta ocupada")
                time.sleep(5)
    def __exit__(self, *a):
        try:
            TRAVA.unlink()
        except FileNotFoundError:
            pass

def recalcular_site():
    """Recálculo rápido depois de redesenhar a área: usa o que já foi coletado (cidades inteiras
    no QuintoAndar, VivaReal e OLX) e só refaz o recorte pelo perímetro novo e a publicação."""
    with Trava(espera_max=1800):
        estado = carregar(ESTADO, {})
        meta = carregar(META, {"fontes": {}})
        gerar_site(estado, meta)
        publicar()

if __name__ == "__main__":
    try:
        if "--recalcular" in sys.argv:
            recalcular_site()
        else:
            with Trava():
                main()
    except Exception:
        log("ERRO GERAL:\n" + traceback.format_exc())
        sys.exit(1)
