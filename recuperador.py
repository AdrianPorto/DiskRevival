# -*- coding: utf-8 -*-
"""Recuperador de arquivos (somente leitura na origem).
Procura fotos, documentos, músicas e vídeos pelas assinaturas."""
import ctypes
import hashlib
import json
import io
import os
import queue
import shutil
import struct
import subprocess
import sys
import threading
import time
import urllib.request
import zipfile
import zlib

VERSAO = "2.0.0"
# Endereço HTTPS do arquivo versao.json (veja publicar.py)
URL_ATUALIZACAO = "https://github.com/AdrianPorto/DiskRevival/dev/versao.json"

BLOCO = 4096
PEDACO = 4 * 1024 * 1024
WINDOWS = os.name == "nt"

OK, RUIM, PARCIAL = "Íntegro", "Corrompido", "Incompleto"


# ---------------------------------------------------------------- leitura
def _ioctl(arquivo, codigo, tamanho):
    import msvcrt
    from ctypes import wintypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.DeviceIoControl.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
        ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p]
    saida = ctypes.create_string_buffer(tamanho)
    n = wintypes.DWORD()
    h = msvcrt.get_osfhandle(arquivo.fileno())
    if not k.DeviceIoControl(h, codigo, None, 0, saida, tamanho,
                             ctypes.byref(n), None):
        raise ctypes.WinError(ctypes.get_last_error())
    return saida.raw


class Origem:
    """Volume (ex.: D:) ou arquivo de imagem, aberto somente para leitura."""

    def __init__(self, caminho):
        self.volume = WINDOWS and len(caminho.rstrip("\\")) == 2 \
            and caminho[1] == ":"
        real = "\\\\.\\" + caminho[:2] if self.volume else caminho
        self.f = open(real, "rb", buffering=0)
        if self.volume:
            dados = _ioctl(self.f, 0x7405C, 8)      # tamanho do volume
            self.tamanho = struct.unpack("<q", dados)[0]
        else:
            self.tamanho = os.path.getsize(caminho)
        self.ruins = set()

    def _bruto(self, pos, n):
        self.f.seek(pos)
        partes = []
        while n > 0:
            d = self.f.read(n)
            if not d:
                break
            partes.append(d)
            n -= len(d)
        return b"".join(partes)

    def ler(self, pos, n):
        n = max(0, min(n, self.tamanho - pos))
        if not n:
            return b""
        ini = pos - pos % BLOCO
        fim = (pos + n + BLOCO - 1) // BLOCO * BLOCO
        fim = min(fim, self.tamanho)      # não lê além do fim do volume
        try:
            dados = self._bruto(ini, fim - ini)
        except OSError:
            # Lê bloco a bloco; setor ilegível vira zeros e não é repetido
            partes = []
            for p in range(ini, fim, BLOCO):
                esperado = max(0, min(BLOCO, self.tamanho - p))
                if p in self.ruins:
                    partes.append(bytes(esperado))
                    continue
                try:
                    partes.append(self._bruto(p, esperado))
                except OSError:
                    self.ruins.add(p)
                    partes.append(bytes(esperado))
            dados = b"".join(partes)
        return dados[pos - ini:pos - ini + n]

    def tem_erro(self, pos, n):
        return any(p < pos + n and p + BLOCO > pos for p in self.ruins)

    def fechar(self):
        self.f.close()


class Janela:
    """Dados a partir de um deslocamento, carregados conforme necessário."""

    def __init__(self, origem, inicio, limite, parar):
        self.o, self.i, self.parar = origem, inicio, parar
        self.limite = min(limite, origem.tamanho - inicio)
        self.b = bytearray()

    def garantir(self, n):
        while len(self.b) < min(n, self.limite):
            if self.parar.is_set():
                return False
            falta = min(1024 * 1024, self.limite - len(self.b))
            d = self.o.ler(self.i + len(self.b), falta)
            if not d:
                break
            self.b += d
        return len(self.b) >= n

    def achar(self, padrao, desde):
        while True:
            p = self.b.find(padrao, desde)
            if p >= 0:
                return p
            desde = max(desde, len(self.b) - len(padrao) + 1)
            antes = len(self.b)
            self.garantir(antes + 1)
            if len(self.b) == antes:
                return -1


# ---------------------------------------------------------------- análise
def analisar_png(j):
    pos, estado, primeiro = 8, OK, True
    while True:
        if not j.garantir(pos + 8):
            return pos, PARCIAL
        n = struct.unpack(">I", j.b[pos:pos + 4])[0]
        tipo = bytes(j.b[pos + 4:pos + 8])
        if primeiro and (tipo != b"IHDR" or n != 13):
            return None
        primeiro = False
        if not tipo.isalpha() or not j.garantir(pos + 12 + n):
            return pos, PARCIAL
        crc = struct.unpack(">I", j.b[pos + 8 + n:pos + 12 + n])[0]
        if zlib.crc32(j.b[pos + 4:pos + 8 + n]) != crc:
            estado = RUIM
        pos += 12 + n
        if tipo == b"IEND":
            return pos, estado


def analisar_jpg(j):
    pos, varredura = 2, False
    while True:
        if not j.garantir(pos + 2) or j.b[pos] != 0xFF:
            return (pos, PARCIAL) if varredura else None
        m = j.b[pos + 1]
        if m == 0xFF:
            pos += 1
            continue
        if m == 0xD9:
            return (pos + 2, OK) if varredura else None
        if m == 0x01 or 0xD0 <= m <= 0xD7:
            pos += 2
            continue
        if m < 0xC0 or m == 0xD8 or not j.garantir(pos + 4):
            return (pos, PARCIAL) if varredura else None
        n = struct.unpack(">H", j.b[pos + 2:pos + 4])[0]
        if n < 2 or not j.garantir(pos + 2 + n):
            return (pos, PARCIAL) if varredura else None
        pos += 2 + n
        if m == 0xDA:                       # dados comprimidos da imagem
            varredura = True
            while True:
                p = j.achar(b"\xff", pos)
                if p < 0 or not j.garantir(p + 2):
                    return len(j.b), PARCIAL
                seg = j.b[p + 1]
                if seg == 0 or 0xD0 <= seg <= 0xD7:
                    pos = p + 2
                elif seg == 0xFF:
                    pos = p + 1
                else:
                    pos = p
                    break


def analisar_pdf(j):
    fim, desde = -1, 5
    prox = 512
    while j.garantir(prox) or len(j.b) > desde:
        # para no próximo PDF que comece em um setor
        outro = -1
        while prox + 5 <= len(j.b):
            if j.b[prox:prox + 5] == b"%PDF-":
                outro = prox
                break
            prox += 512
        teto = outro if outro >= 0 else len(j.b)
        while True:
            p = j.b.find(b"%%EOF", desde, teto)
            if p < 0:
                break
            fim, desde = p + 5, p + 5
        if outro >= 0 or len(j.b) >= j.limite or j.parar.is_set():
            break
        # depois de um %%EOF, 8 MB sem outro encerram a busca
        if fim >= 0 and len(j.b) - fim > 8 * 1024 * 1024:
            break
        desde = max(desde, len(j.b) - 4)
        antes = len(j.b)
        j.garantir(antes + 1)
        if len(j.b) == antes:
            break
    if fim < 0:
        return min(len(j.b), 1024 * 1024), PARCIAL
    while fim < len(j.b) and j.b[fim] in (10, 13):
        fim += 1
    valido = j.b.find(b"startxref", 0, fim) >= 0
    return fim, OK if valido else RUIM


def analisar_zip(j):
    desde = 4
    while True:
        p = j.achar(b"PK\x05\x06", desde)
        if p < 0 or not j.garantir(p + 22):
            return min(len(j.b), 1024 * 1024), PARCIAL, "zip"
        tam_dir, ini_dir, com = struct.unpack("<IIH", j.b[p + 12:p + 22])
        if tam_dir + ini_dir == p:
            break
        desde = p + 4
    j.garantir(p + 22 + com)
    fim = min(p + 22 + com, len(j.b))
    ext, estado = "zip", OK
    try:
        with zipfile.ZipFile(io.BytesIO(bytes(j.b[:fim]))) as z:
            nomes = z.namelist()
            for pasta, e in (("word/", "docx"), ("xl/", "xlsx"),
                             ("ppt/", "pptx")):
                if any(x.startswith(pasta) for x in nomes):
                    ext = e
            if z.testzip() is not None:
                estado = RUIM
    except RuntimeError:                    # protegido por senha
        estado = "Não verificado"
    except Exception:
        estado = RUIM
    return fim, estado, ext


# ---------------------------------------------------- músicas e vídeos
KBPS = {(3, 3): (32, 64, 96, 128, 160, 192, 224, 256, 288, 320, 352, 384, 416, 448),
        (3, 2): (32, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384),
        (3, 1): (32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320),
        (2, 3): (32, 48, 56, 64, 80, 96, 112, 128, 144, 160, 176, 192, 224, 256),
        (2, 2): (8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160),
        (2, 1): (8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160)}


def quadro_mp3(h):
    """Tamanho do quadro MPEG a partir de 4 bytes, ou 0 se inválido."""
    if len(h) < 4 or h[0] != 0xFF or h[1] & 0xE0 != 0xE0:
        return 0
    versao, camada = h[1] >> 3 & 3, h[1] >> 1 & 3
    br, sr, extra = h[2] >> 4, h[2] >> 2 & 3, h[2] >> 1 & 1
    if versao == 1 or camada == 0 or br in (0, 15) or sr == 3:
        return 0
    taxa = KBPS[(3 if versao == 3 else 2, camada)][br - 1] * 1000
    freq = (44100, 48000, 32000)[sr] // {3: 1, 2: 2, 0: 4}[versao]
    if camada == 3:                       # camada I
        return (12 * taxa // freq + extra) * 4
    fator = 72 if camada == 1 and versao != 3 else 144
    return fator * taxa // freq + extra


def titulo_id3(tag):
    """Nome da música (artista - título) gravado dentro do MP3."""
    if len(tag) < 10 or tag[3] not in (3, 4):
        return ""
    pos, campos = 10, {}
    while pos + 10 <= len(tag):
        nome = bytes(tag[pos:pos + 4])
        b = tag[pos + 4:pos + 8]
        n = int.from_bytes(b, "big") if tag[3] == 3 else \
            b[0] << 21 | b[1] << 14 | b[2] << 7 | b[3]
        if not nome.strip(b"\0") or n <= 0 or pos + 10 + n > len(tag):
            break
        if nome in (b"TIT2", b"TPE1"):
            d = bytes(tag[pos + 10:pos + 10 + n])
            cod = {0: "latin-1", 1: "utf-16", 2: "utf-16-be", 3: "utf-8"}
            texto = d[1:].decode(cod.get(d[0], "latin-1"), "ignore")
            campos[nome] = texto.split("\0")[0].strip()
        pos += 10 + n
    return " - ".join(x for x in (campos.get(b"TPE1"),
                                  campos.get(b"TIT2")) if x)


def analisar_mp3(j):
    pos, nome = 0, ""
    if j.garantir(10) and j.b[:3] == b"ID3":
        b = j.b[6:10]
        if any(x & 0x80 for x in b):
            return None
        pos = 10 + (b[0] << 21 | b[1] << 14 | b[2] << 7 | b[3])
        if j.b[5] & 0x10:
            pos += 10
        if not j.garantir(pos):
            return None
        nome = titulo_id3(j.b[:pos])
        # algumas músicas têm preenchimento depois da etiqueta
        while j.garantir(pos + 1) and j.b[pos] == 0 and pos < j.limite:
            pos += 1
    quadros = 0
    while j.garantir(pos + 4):
        n = quadro_mp3(j.b[pos:pos + 4])
        if not n or not j.garantir(pos + n):
            break
        pos += n
        quadros += 1
    if quadros < 8:
        return None
    j.garantir(pos + 128)
    resto = bytes(j.b[pos:pos + 128])
    if resto[:3] == b"TAG" and len(resto) == 128:
        pos, estado = pos + 128, OK
    elif not resto.strip(b"\0") or resto[:3] in (b"ID3", b"APE"):
        estado = OK
    else:
        estado = PARCIAL
    return pos, estado, "mp3", nome


def analisar_ogg(j):
    pos, abertos = 0, set()
    while j.garantir(pos + 27) and j.b[pos:pos + 4] == b"OggS":
        flags, serie = j.b[pos + 5], bytes(j.b[pos + 14:pos + 18])
        q = j.b[pos + 26]
        if not j.garantir(pos + 27 + q):
            break
        n = 27 + q + sum(j.b[pos + 27:pos + 27 + q])
        if not j.garantir(pos + n):
            break
        pos += n
        if flags & 2:
            abertos.add(serie)
        if flags & 4:
            abertos.discard(serie)
            if not abertos:
                return pos, OK
    return (pos, PARCIAL) if pos else None


# Os formatos abaixo informam o próprio tamanho: só o cabeçalho é lido.
def analisar_riff(j):
    if not j.garantir(12):
        return None
    ext = {b"WAVE": "wav", b"AVI ": "avi",
           b"WEBP": "webp"}.get(bytes(j.b[8:12]))
    n = struct.unpack("<I", j.b[4:8])[0] + 8
    if not ext or n < 44:
        return None
    return min(n, j.limite), OK if n <= j.limite else PARCIAL, ext


def analisar_mp4(j):
    o, pos, vistos = j.o, 0, set()
    conhecidos = {b"ftyp", b"moov", b"mdat", b"free", b"skip", b"wide",
                  b"uuid", b"meta", b"pdin", b"moof", b"mfra", b"udta",
                  b"pnot", b"sidx", b"styp"}
    marca = o.ler(j.i + 8, 4)
    while pos + 8 <= j.limite and not j.parar.is_set():
        h = o.ler(j.i + pos, 16)
        n, tipo = struct.unpack(">I", h[:4])[0], h[4:8]
        if tipo not in conhecidos or (pos and tipo == b"ftyp"):
            break
        if n == 1 and len(h) == 16:
            n = struct.unpack(">Q", h[8:16])[0]
        if n < 8:
            break
        vistos.add(tipo)
        pos += n
        if pos > j.limite:
            pos = j.limite
            vistos.add(b"cortado")
            break
    if not vistos & {b"moov", b"mdat"}:
        return None
    completo = {b"moov", b"mdat"} <= vistos and b"cortado" not in vistos
    ext = {b"M4A ": "m4a", b"M4B ": "m4a", b"qt  ": "mov",
           b"heic": "heic", b"3gp4": "3gp", b"3gp5": "3gp"}.get(marca, "mp4")
    return pos, OK if completo else PARCIAL, ext


ASF = bytes.fromhex("3026b2758e66cf11a6d900aa0062ce6c")
ASF_ARQ = bytes.fromhex("a1dcab8c47a9cf118ee400c00c205365")


def analisar_wma(j):
    j.garantir(65536)
    p = j.b.find(ASF_ARQ)
    if j.b[:16] != ASF or p < 0 or len(j.b) < p + 48:
        return None
    n = struct.unpack("<Q", j.b[p + 40:p + 48])[0]
    if n < p + 104:
        return None
    return min(n, j.limite), OK if n <= j.limite else PARCIAL


def analisar_bmp(j):
    if not j.garantir(30):
        return None
    n = struct.unpack("<I", j.b[2:6])[0]
    if j.b[6:10] != bytes(4) or j.b[14] not in (12, 40, 108, 124) or n < 30:
        return None
    return min(n, j.limite), OK if n <= j.limite else PARCIAL


def identificar(c):
    """Escolhe o analisador pelo começo do setor."""
    for assinatura, ext, analisar, max_mb in TIPOS:
        if c.startswith(assinatura):
            return ext, analisar, max_mb
    if c[4:8] == b"ftyp":
        return "mp4", analisar_mp4, 8192
    if quadro_mp3(c[:4]) and c[1] >> 1 & 3 == 1:    # MP3 sem etiqueta
        return "mp3", analisar_mp3, 100
    return None


# ------------------------------------------------------------- REAPER
def analisar_rpp(j):
    """Projeto de texto: termina quando todos os blocos < > se fecham."""
    pos, nivel = 0, 0
    while not j.parar.is_set():
        p = j.achar(b"\n", pos)
        fim = len(j.b) if p < 0 else p + 1
        linha = bytes(j.b[pos:fim])
        zero = linha.find(0)
        if zero >= 0:
            linha, fim, p = linha[:zero], pos + zero, -1
        texto = linha.strip()
        if texto.startswith(b"<"):
            nivel += 1
        elif texto == b">":
            nivel -= 1
            if nivel == 0:
                return fim, OK, "rpp"
        pos = fim
        if p < 0:
            break
    return pos, PARCIAL, "rpp"


def analisar_aiff(j):
    if not j.garantir(12) or bytes(j.b[8:12]) not in (b"AIFF", b"AIFC"):
        return None
    n = struct.unpack(">I", j.b[4:8])[0] + 8
    return min(n, j.limite), OK if n <= j.limite else PARCIAL


def analisar_rf64(j):
    """WAV com mais de 4 GB."""
    if not j.garantir(36) or bytes(j.b[8:16]) != b"WAVEds64":
        return None
    n = struct.unpack("<Q", j.b[20:28])[0] + 8
    if n < 44:
        return None
    return min(n, j.limite), OK if n <= j.limite else PARCIAL


TIPOS = [
    (b"<REAPER_PROJECT", "rpp", analisar_rpp, 200),
    (b"FORM", "aiff", analisar_aiff, 4096),
    (b"RF64", "wav", analisar_rf64, 16384),
    (b"ID3", "mp3", analisar_mp3, 100),
    (b"OggS", "ogg", analisar_ogg, 100),
    (b"RIFF", "wav", analisar_riff, 4096),
    (ASF, "wma", analisar_wma, 4096),
    (b"BM", "bmp", analisar_bmp, 100),
    (b"\xff\xd8\xff", "jpg", analisar_jpg, 50),
    (b"\x89PNG\r\n\x1a\n", "png", analisar_png, 50),
    (b"%PDF-", "pdf", analisar_pdf, 200),
    (b"PK\x03\x04", "zip", analisar_zip, 200),
]


def varrer(origem, parar, achado, progresso):
    pos, pular_ate = 0, 0
    progresso(0, origem.tamanho, 0)
    while pos < origem.tamanho and not parar.is_set():
        dados = origem.ler(pos, PEDACO)
        if not dados:
            break
        for rel in range(0, len(dados), 512):
            ini = pos + rel
            if ini < pular_ate or parar.is_set():
                continue
            achou = identificar(dados[rel:rel + 16])
            if not achou:
                continue
            ext, analisar, max_mb = achou
            j = Janela(origem, ini, max_mb * 1024 * 1024, parar)
            r = analisar(j)
            if r is None or parar.is_set():
                continue
            tam, estado = r[0], r[1]
            ext = r[2] if len(r) > 2 else ext
            nome = r[3] if len(r) > 3 else ""
            if origem.tem_erro(ini, tam):
                estado = RUIM
            achado({"inicio": ini, "tamanho": tam, "ext": ext,
                    "estado": estado, "nome": nome})
            # evita listar pedaços internos de um arquivo já encontrado
            if estado == OK or ext in ("mp3", "ogg"):
                pular_ate = ini + tam
        if parar.is_set():      # o pedaço atual não foi analisado até o fim
            break
        pos += len(dados)
        progresso(pos, origem.tamanho, len(origem.ruins))


def salvar(origem, item, pasta, parar=None, avanco=None):
    """Copia um arquivo. Devolve None se for interrompido."""
    sub = os.path.join(pasta, item["ext"])
    os.makedirs(sub, exist_ok=True)
    marca = "" if item["estado"] == OK else "_verificar"
    nome = "".join(c for c in item.get("nome", "")
                   if c.isalnum() or c in " -_()").strip()[:80]
    base = os.path.join(sub, "%s_%012X%s" % (nome or "arquivo",
                                             item["inicio"], marca))
    destino, n = base + "." + item["ext"], 1
    while os.path.exists(destino):
        destino, n = "%s_%d.%s" % (base, n, item["ext"]), n + 1
    completo = False
    try:
        with open(destino, "wb") as s:
            feito = 0
            while feito < item["tamanho"]:
                if parar is not None and parar.is_set():
                    return None
                d = origem.ler(item["inicio"] + feito,
                               min(PEDACO, item["tamanho"] - feito))
                if not d:
                    break
                s.write(d)
                feito += len(d)
                if avanco:
                    avanco(len(d))
        completo = True
    finally:
        if not completo:            # não deixa arquivo pela metade
            try:
                os.remove(destino)
            except OSError:
                pass
    # erro de leitura percebido só durante a cópia
    if not marca and origem.tem_erro(item["inicio"], item["tamanho"]):
        novo = "%s_verificar.%s" % (os.path.splitext(destino)[0], item["ext"])
        os.replace(destino, novo)
        destino = novo
    return destino


def numero_do_disco(letra):
    with open("\\\\.\\" + letra, "rb", buffering=0) as f:
        return struct.unpack("<III", _ioctl(f, 0x2D1080, 12))[1]


def destino_seguro(origem, pasta):
    """Recusa salvar no mesmo disco físico da origem."""
    if not WINDOWS:
        return True
    a = os.path.splitdrive(os.path.abspath(origem))[0].upper()
    b = os.path.splitdrive(os.path.realpath(pasta))[0].upper()
    if len(b) != 2:
        return False            # use uma pasta com letra de unidade
    if a == b:
        return False
    if len(origem.rstrip("\\")) == 2:
        try:
            return numero_do_disco(a) != numero_do_disco(b)
        except OSError:
            return False        # sem confirmação, não grava
    return True


# ---------------------------------------------------------- atualização
def numero_versao(texto):
    return tuple(int(x) for x in str(texto).strip().split("."))


def resumo(dados):
    """SHA-256 que ignora a diferença de fim de linha Windows/Linux."""
    return hashlib.sha256(dados.replace(b"\r\n", b"\n")).hexdigest()


def baixar(url, limite=5 * 1024 * 1024):
    if not url.lower().startswith("https://"):
        raise ValueError("A atualização só aceita endereços https://")
    pedido = urllib.request.Request(url, headers={
        "User-Agent": "Recuperador/" + VERSAO, "Cache-Control": "no-cache"})
    with urllib.request.urlopen(pedido, timeout=15) as r:
        if not r.geturl().lower().startswith("https://"):
            raise ValueError("Redirecionamento sem https")
        dados = r.read(limite + 1)
    if len(dados) > limite:
        raise ValueError("Arquivo de atualização grande demais")
    return dados


def procurar_atualizacao(url):
    """Devolve os dados da versão nova, ou None se já está atualizado."""
    info = json.loads(baixar(url).decode("utf-8-sig"))
    if numero_versao(info["versao"]) <= numero_versao(VERSAO):
        return None
    return info


def instalar_atualizacao(info, caminho):
    dados = baixar(info["url"])
    if resumo(dados) != str(info["sha256"]).lower():
        raise ValueError("O arquivo baixado não confere (SHA-256)")
    compile(dados, caminho, "exec")         # recusa arquivo quebrado
    shutil.copy2(caminho, caminho + ".bak")
    with open(caminho + ".novo", "wb") as f:
        f.write(dados)
    os.replace(caminho + ".novo", caminho)


# ---------------------------------------------------------------- janela
FUNDO, PAINEL, CAMPO = "#0d0f14", "#161a23", "#212735"
TEXTO, FRACO, COR = "#eef1f7", "#8c95a8", "#ff6b00"
VERDE, VERMELHO, AMARELO = "#35d07f", "#ff4d5e", "#ffc247"
MUSICAS = ("mp3", "wav", "wma", "ogg", "m4a", "aiff")


def formato_mb(n):
    texto = "{:,.1f}".format(n / 1048576)
    return texto.replace(",", "_").replace(".", ",").replace("_", ".") + " MB"


def formato_tempo(s):
    s = int(s)
    return "%02d:%02d:%02d" % (s // 3600, s % 3600 // 60, s % 60)


def interface():
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    if WINDOWS:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    app = tk.Tk()
    app.title("Recuperador de Arquivos " + VERSAO)
    escala = max(1.0, app.winfo_fpixels("1i") / 96)

    def px(v):
        return int(v * escala)

    largura = min(px(1080), app.winfo_screenwidth() - 40)
    altura = min(px(760), app.winfo_screenheight() - 80)
    app.geometry("%dx%d" % (largura, altura))
    app.minsize(min(px(900), largura), min(px(620), altura))
    app.configure(bg=FUNDO)

    fila, parar, itens = queue.Queue(), threading.Event(), []
    est = {"ocupado": "", "origem": "", "inicio": 0, "erros": 0,
           "feito": 0, "total": 0, "novidade": None, "verificando": False,
           "fechado": False}
    avisos = []
    fonte = "Segoe UI"

    estilo = ttk.Style(app)
    estilo.theme_use("clam")
    estilo.configure(".", background=FUNDO, foreground=TEXTO,
                     font=(fonte, 10), bordercolor=CAMPO,
                     lightcolor=CAMPO, darkcolor=CAMPO, focuscolor=COR)
    estilo.configure("TCombobox", fieldbackground=CAMPO, background=CAMPO,
                     arrowcolor=COR, foreground=TEXTO, padding=px(6))
    estilo.map("TCombobox", fieldbackground=[("readonly", CAMPO)])
    app.option_add("*TCombobox*Listbox.background", CAMPO)
    app.option_add("*TCombobox*Listbox.foreground", TEXTO)
    app.option_add("*TCombobox*Listbox.selectBackground", COR)
    estilo.configure("Treeview", background=PAINEL, fieldbackground=PAINEL,
                     foreground=TEXTO, rowheight=px(26), borderwidth=0)
    estilo.map("Treeview", background=[("selected", COR)],
               foreground=[("selected", "#000000")])
    estilo.configure("Treeview.Heading", background=CAMPO, foreground=COR,
                     font=(fonte, 10, "bold"), relief="flat", padding=px(5))
    estilo.map("Treeview.Heading", background=[("active", CAMPO)])
    estilo.configure("Vertical.TScrollbar", background=CAMPO,
                     troughcolor=PAINEL, arrowcolor=COR)
    estilo.map("Vertical.TScrollbar", background=[("active", COR)])

    def botao(pai, texto, comando, forte=False):
        normal = COR if forte else CAMPO
        sobre = "#ff8a33" if forte else "#303849"
        b = tk.Button(pai, text=texto, command=comando, bg=normal,
                      fg="#000000" if forte else TEXTO, relief="flat", bd=0,
                      activebackground=sobre,
                      activeforeground="#000000" if forte else TEXTO,
                      disabledforeground="#59606f", cursor="hand2",
                      font=(fonte, 10, "bold"), padx=px(14), pady=px(7))
        b.bind("<Enter>", lambda e: str(b["state"]) != "disabled"
               and b.configure(bg=sobre))
        b.bind("<Leave>", lambda e: b.configure(bg=normal))
        return b

    # cabeçalho
    cab = tk.Frame(app, bg=FUNDO)
    cab.pack(fill="x", padx=px(18), pady=(px(14), px(8)))
    tk.Label(cab, text="●", fg=COR, bg=FUNDO,
             font=(fonte, 18)).pack(side="left")
    tk.Label(cab, text="RECUPERADOR", fg=TEXTO, bg=FUNDO,
             font=(fonte, 18, "bold")).pack(side="left", padx=px(8))
    tk.Label(cab, text="v" + VERSAO, fg=FRACO, bg=FUNDO,
             font=(fonte, 10)).pack(side="left")
    b_atualizar = botao(cab, "Verificar atualização",
                        lambda: verificar(True))
    b_atualizar.pack(side="right")

    # disco
    topo = tk.Frame(app, bg=PAINEL, padx=px(12), pady=px(10))
    topo.pack(fill="x", padx=px(18))
    tk.Label(topo, text="Disco com defeito", fg=FRACO,
             bg=PAINEL, font=(fonte, 10)).pack(side="left")
    entrada = ttk.Combobox(topo, width=34)
    entrada.pack(side="left", padx=px(10))

    def listar_discos(avisar=False):
        if WINDOWS:
            mascara = ctypes.windll.kernel32.GetLogicalDrives()
            entrada["values"] = [chr(65 + i) + ":" for i in range(26)
                                 if mascara >> i & 1 and i != 2]
        if avisar:
            notificar("Lista de discos atualizada.")

    def abrir_imagem():
        c = filedialog.askopenfilename(title="Imagem de disco")
        if c:
            entrada.set(c)
            notificar("Imagem escolhida: " + os.path.basename(c))
        else:
            notificar("Nenhuma imagem escolhida.")

    b_discos = botao(topo, "Atualizar lista", lambda: listar_discos(True))
    b_discos.pack(side="left")
    b_imagem = botao(topo, "Abrir imagem...", abrir_imagem)
    b_imagem.pack(side="left", padx=px(8))
    b_parar = botao(topo, "■  Parar", lambda: pedir_parada())
    b_parar.pack(side="right")
    b_varrer = botao(topo, "▶  Varrer", lambda: iniciar(), True)
    b_varrer.pack(side="right", padx=px(8))

    # progresso
    prog = tk.Frame(app, bg=PAINEL, padx=px(12), pady=px(10))
    prog.pack(fill="x", padx=px(18), pady=px(10))
    situacao = tk.StringVar(value="Escolha o disco e clique em Varrer.")
    tk.Label(prog, textvariable=situacao, fg=TEXTO, bg=PAINEL, anchor="w",
             font=(fonte, 11, "bold")).pack(fill="x")
    barra = tk.Canvas(prog, height=px(26), bg=CAMPO, highlightthickness=0)
    barra.pack(fill="x", pady=px(8))
    fracao = [0.0]

    def desenhar(valor=None):
        if valor is not None:
            fracao[0] = max(0.0, min(1.0, valor))
        w, h = barra.winfo_width(), int(barra["height"])
        barra.delete("all")
        barra.create_rectangle(0, 0, w * fracao[0], h, fill=COR, width=0)
        barra.create_text(w / 2, h / 2, text="%.1f%%" % (100 * fracao[0]),
                          fill="#000000" if fracao[0] > .52 else TEXTO,
                          font=(fonte, 10, "bold"))

    barra.bind("<Configure>", lambda e: desenhar())
    cartoes = tk.Frame(prog, bg=PAINEL)
    cartoes.pack(fill="x")
    valores, titulos = {}, {}
    for col, (chave, titulo) in enumerate((
            ("lido", "LIDO"), ("falta", "FALTA LER"), ("total", "TOTAL"),
            ("vel", "VELOCIDADE"), ("tempo", "TEMPO"),
            ("resta", "TEMPO RESTANTE"), ("achados", "ENCONTRADOS"),
            ("erros", "BLOCOS COM ERRO"))):
        q = tk.Frame(cartoes, bg=CAMPO, padx=px(8), pady=px(6))
        q.grid(row=col // 4, column=col % 4, sticky="nsew",
               padx=px(3), pady=px(3))
        cartoes.columnconfigure(col % 4, weight=1, uniform="c")
        titulos[chave] = tk.Label(q, text=titulo, fg=FRACO, bg=CAMPO,
                                  font=(fonte, 8, "bold"))
        titulos[chave].pack(anchor="w")
        valores[chave] = tk.Label(q, text="—", fg=TEXTO, bg=CAMPO,
                                  font=(fonte, 13, "bold"))
        valores[chave].pack(anchor="w")

    # parte de baixo (empacotada antes da lista para não sumir)
    registro = tk.Listbox(app, height=4, bg=PAINEL, fg=FRACO, bd=0,
                          highlightthickness=0, font=(fonte, 9),
                          selectbackground=CAMPO)
    registro.pack(side="bottom", fill="x", padx=px(18), pady=(0, px(12)))
    tk.Label(app, text="HISTÓRICO DE AÇÕES", fg=COR, bg=FUNDO,
             font=(fonte, 8, "bold")).pack(side="bottom", anchor="w",
                                           padx=px(18), pady=(px(6), px(2)))
    acoes = tk.Frame(app, bg=FUNDO)
    acoes.pack(side="bottom", fill="x", padx=px(18), pady=(px(8), 0))

    quadro = tk.Frame(app, bg=PAINEL)
    quadro.pack(fill="both", expand=True, padx=px(18))
    colunas = ("n", "tipo", "nome", "tam", "estado")
    lista = ttk.Treeview(quadro, columns=colunas, show="headings", height=4)
    for c, t, w in zip(colunas, ("Nº", "Tipo", "Nome", "Tamanho", "Estado"),
                       (60, 70, 360, 120, 130)):
        lista.heading(c, text=t, anchor="w")
        lista.column(c, width=px(w), stretch=c == "nome")
    lista.tag_configure(RUIM, foreground=VERMELHO)
    lista.tag_configure(PARCIAL, foreground=AMARELO)
    rolagem = ttk.Scrollbar(quadro, command=lista.yview)
    lista.configure(yscrollcommand=rolagem.set)
    lista.pack(side="left", fill="both", expand=True)
    rolagem.pack(side="right", fill="y")

    # notificações
    def chamar_atencao():
        if WINDOWS:
            try:
                import winsound
                winsound.MessageBeep()
                if app.focus_displayof() is None:
                    ctypes.windll.user32.FlashWindow(
                        int(app.wm_frame(), 16), True)
            except Exception:
                pass

    def notificar(texto, cor=COR, som=False):
        registro.insert(0, time.strftime("%H:%M:%S") + "   " + texto)
        registro.delete(200, "end")
        caixa = tk.Frame(app, bg=cor)
        tk.Label(caixa, text=texto, bg=CAMPO, fg=TEXTO, justify="left",
                 wraplength=px(300), anchor="w", width=36,
                 font=(fonte, 10), padx=px(12), pady=px(10)
                 ).pack(padx=(px(5), 0))
        avisos.append(caixa)
        while len(avisos) > 3:
            avisos.pop(0).destroy()
        posicionar()

        def sumir():
            if caixa in avisos:
                avisos.remove(caixa)
                caixa.destroy()
                posicionar()

        app.after(5000, sumir)
        if som:
            chamar_atencao()

    def posicionar():
        y = -px(16)
        for caixa in reversed(avisos):
            caixa.place(relx=1.0, rely=1.0, x=-px(16), y=y, anchor="se")
            caixa.lift()
            caixa.update_idletasks()
            y -= caixa.winfo_reqheight() + px(8)

    # ações
    def controles():
        ocupado = bool(est["ocupado"])
        for b in (b_varrer, b_discos, b_imagem, b_recuperar, b_atualizar):
            b.configure(state="disabled" if ocupado else "normal")
        b_parar.configure(state="normal" if ocupado else "disabled")
        entrada.configure(state="disabled" if ocupado else "normal")

    def trabalhar(tipo, funcao):
        est.update(ocupado=tipo, inicio=time.time(), erros=0)
        parar.clear()
        controles()

        def rodar():
            try:
                funcao()
            except Exception as e:
                fila.put(("erro", str(e)))
            fila.put(("fim", None))

        threading.Thread(target=rodar, daemon=True).start()

    def pedir_parada():
        if not est["ocupado"]:
            notificar("Não há nada em andamento.")
            return
        parar.set()
        situacao.set("Parando... aguardando a leitura atual terminar.")
        notificar("Parada solicitada.", AMARELO)

    def iniciar():
        c = entrada.get().strip()
        if est["ocupado"]:
            return
        if not c:
            notificar("Escolha um disco primeiro.", AMARELO, True)
            return
        if itens and not messagebox.askyesno(
                "Nova varredura", "A lista atual será apagada. Continuar?"):
            notificar("Nova varredura cancelada.")
            return
        itens.clear()
        lista.delete(*lista.get_children())
        est.update(origem=c, feito=0, total=0)
        desenhar(0)
        for chave, t in (("lido", "LIDO"), ("falta", "FALTA LER")):
            titulos[chave].configure(text=t)
        for v in valores.values():
            v.configure(text="—")
        valores["achados"].configure(text="0")
        valores["erros"].configure(text="0", fg=TEXTO)

        def f():
            o = Origem(c)
            try:
                varrer(o, parar, lambda i: fila.put(("item", i)),
                       lambda *p: fila.put(("prog", p)))
            finally:
                o.fechar()
            fila.put(("fim_varredura", parar.is_set()))

        situacao.set("Varrendo " + c + " ...")
        notificar("Varredura iniciada em " + c)
        trabalhar("varrer", f)

    def recuperar():
        if est["ocupado"]:
            return
        escolhidos = [itens[int(i)] for i in lista.selection()]
        if not escolhidos:
            notificar("Selecione arquivos na lista.", AMARELO, True)
            return
        pasta = filedialog.askdirectory(title="Pasta em OUTRO disco")
        if not pasta:
            notificar("Recuperação cancelada.")
            return
        c = est["origem"]
        if not destino_seguro(c, pasta):
            notificar("Destino recusado.", VERMELHO, True)
            messagebox.showerror(
                "Destino recusado",
                "Escolha uma pasta em outro disco físico.")
            return
        total = sum(i["tamanho"] for i in escolhidos)
        livre = shutil.disk_usage(pasta).free
        if total > livre:
            notificar("Espaço insuficiente no destino.", VERMELHO, True)
            messagebox.showerror(
                "Sem espaço", "Necessário: %s\nLivre: %s"
                % (formato_mb(total), formato_mb(livre)))
            return
        est.update(feito=0, total=total)
        desenhar(0)
        titulos["lido"].configure(text="SALVO")
        titulos["falta"].configure(text="FALTA SALVAR")
        for chave in ("vel", "resta"):
            valores[chave].configure(text="—")

        def f():
            o = Origem(c)
            salvos = 0
            try:
                for n, item in enumerate(escolhidos, 1):
                    if parar.is_set():
                        break
                    fila.put(("arquivo", (n, len(escolhidos))))
                    if salvar(o, item, pasta, parar,
                              lambda q: fila.put(("bytes", q))):
                        salvos += 1
                    fila.put(("erros", len(o.ruins)))
            finally:
                o.fechar()
                fila.put(("fim_recuperacao",
                          (salvos, len(escolhidos), parar.is_set())))

        notificar("Recuperação iniciada: %d arquivo(s)." % len(escolhidos))
        trabalhar("recuperar", f)

    def selecionar(filtro, nome):
        ids = [str(k) for k, v in enumerate(itens) if filtro(v)]
        lista.selection_set(ids)
        notificar("%s: %d arquivo(s) selecionado(s)." % (nome, len(ids)))

    for texto, filtro, nome in (
            ("Todos", lambda v: True, "Todos"),
            ("Músicas", lambda v: v["ext"] in MUSICAS, "Músicas"),
            ("REAPER", lambda v: v["ext"] == "rpp", "REAPER"),
            ("Limpar seleção", lambda v: False, "Seleção limpa")):
        botao(acoes, texto, lambda f=filtro, n=nome: selecionar(f, n)
              ).pack(side="left", padx=(0, px(8)))
    b_recuperar = botao(acoes, "⬇  Recuperar selecionados", recuperar, True)
    b_recuperar.pack(side="right")

    # atualização
    def verificar(manual):
        if est["verificando"]:
            return
        if not URL_ATUALIZACAO:
            if manual:
                notificar("Atualização ainda não configurada.", AMARELO, True)
            return
        est["verificando"] = True
        if manual:
            notificar("Procurando atualização...")

        def f():
            try:
                r = procurar_atualizacao(URL_ATUALIZACAO)
                fila.put(("versao", (r, manual)))
            except Exception as e:
                fila.put(("falha_versao", str(e)))

        threading.Thread(target=f, daemon=True).start()

    def oferecer(info):
        if est["ocupado"]:                  # não interrompe uma operação
            est["novidade"] = info
            return
        est["novidade"] = None
        texto = ("A versão %s está disponível (você usa a %s).\n\n%s\n\n"
                 "Atualizar agora? A lista atual será perdida."
                 % (info["versao"], VERSAO, info.get("notas", "")))
        if not messagebox.askyesno("Atualização disponível", texto):
            notificar("Atualização adiada.", AMARELO)
            return
        try:
            situacao.set("Baixando a atualização...")
            app.update_idletasks()
            caminho = os.path.abspath(__file__)
            instalar_atualizacao(info, caminho)
        except Exception as e:
            situacao.set("A atualização falhou.")
            notificar("A atualização falhou: %s" % e, VERMELHO, True)
            return
        messagebox.showinfo("Atualizado", "O programa vai reiniciar.")
        subprocess.Popen([sys.executable, caminho])
        encerrar()

    def encerrar():
        est["fechado"] = True
        app.destroy()

    def progresso_cartoes(feito, total):
        passou = time.time() - est["inicio"]
        valores["lido"].configure(text=formato_mb(feito))
        valores["falta"].configure(text=formato_mb(total - feito))
        valores["total"].configure(text=formato_mb(total))
        if feito and passou > 0.5:
            vel = feito / passou
            valores["vel"].configure(text=formato_mb(vel) + "/s")
            valores["resta"].configure(
                text=formato_tempo((total - feito) / vel))
        desenhar(feito / total if total else 0)

    def mostrar_erros(n):
        if n > est["erros"]:
            if not est["erros"]:
                notificar("O disco apresentou erro de leitura. Se fizer "
                          "barulho, desligue-o.", VERMELHO, True)
            est["erros"] = n
        valores["erros"].configure(text=str(est["erros"]),
                                   fg=VERMELHO if est["erros"] else TEXTO)

    def tratar(tipo, v):
        if tipo == "item":
            itens.append(v)
            k = len(itens) - 1
            lista.insert("", "end", iid=str(k), tags=(v["estado"],), values=(
                k + 1, v["ext"].upper(), v["nome"],
                formato_mb(v["tamanho"]) if v["tamanho"] >= 1048576
                else "%d KB" % max(1, v["tamanho"] // 1024), v["estado"]))
            valores["achados"].configure(text=str(len(itens)))
        elif tipo == "prog":
            est.update(feito=v[0], total=v[1])
            progresso_cartoes(v[0], v[1])
            mostrar_erros(v[2])
        elif tipo == "arquivo":
            situacao.set("Salvando arquivo %d de %d..." % v)
        elif tipo == "bytes":
            est["feito"] += v
            progresso_cartoes(est["feito"], est["total"])
        elif tipo == "erros":
            mostrar_erros(v)
        elif tipo == "fim_varredura":
            titulo = "Varredura parada" if v else "Varredura concluída"
            texto = "%s: %s lidos, %d arquivo(s) encontrado(s)." % (
                titulo, formato_mb(est["feito"]), len(itens))
            situacao.set(texto)
            valores["resta"].configure(text="—" if v else "00:00:00")
            notificar(texto, AMARELO if v else VERDE, True)
        elif tipo == "fim_recuperacao":
            salvos, pedidos, parou = v
            titulo = "Recuperação parada" if parou else "Recuperação encerrada"
            texto = "%s: %d de %d arquivo(s) salvo(s)." % (
                titulo, salvos, pedidos)
            situacao.set(texto)
            notificar(texto, VERDE if salvos == pedidos else AMARELO, True)
        elif tipo == "erro":
            situacao.set("Erro: " + v)
            notificar("Erro: " + v, VERMELHO, True)
            messagebox.showerror("Erro", v)
        elif tipo == "fim":
            est["ocupado"] = ""
            controles()
            if est["novidade"]:
                app.after(500, lambda: est["novidade"]
                          and oferecer(est["novidade"]))
        elif tipo == "versao":
            est["verificando"] = False
            info, manual = v
            if info:
                notificar("Nova versão disponível: %s" % info["versao"],
                          COR, True)
                oferecer(info)
            elif manual:
                notificar("Você já usa a versão mais recente.", VERDE)
        elif tipo == "falha_versao":
            est["verificando"] = False
            notificar("Não foi possível verificar atualizações: " + v,
                      AMARELO)

    def ciclo():
        for _ in range(300):
            if est["fechado"]:
                return
            try:
                tipo, v = fila.get_nowait()
            except queue.Empty:
                break
            try:
                tratar(tipo, v)
            except Exception as e:
                if not est["fechado"]:
                    notificar("Erro na janela: %s" % e, VERMELHO)
        if est["fechado"]:
            return
        if est["ocupado"]:
            valores["tempo"].configure(
                text=formato_tempo(time.time() - est["inicio"]))
        app.after(100, ciclo)

    def fechar():
        if est["ocupado"] and not messagebox.askyesno(
                "Sair", "Há uma operação em andamento. Sair mesmo assim?"):
            notificar("A operação continua.")
            return
        parar.set()
        encerrar()

    app.protocol("WM_DELETE_WINDOW", fechar)
    if WINDOWS:
        try:                                # barra de título escura
            app.update_idletasks()
            valor = ctypes.c_int(1)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                ctypes.c_void_p(int(app.wm_frame(), 16)), 20,
                ctypes.byref(valor), 4)
        except Exception:
            pass
    listar_discos()
    controles()
    notificar("Programa iniciado.")
    ciclo()
    app.after(1500, lambda: verificar(False))
    app.mainloop()


if __name__ == "__main__":
    if WINDOWS and not ctypes.windll.shell32.IsUserAnAdmin():
        # pede permissão de administrador para ler o disco
        ctypes.windll.shell32.ShellExecuteW(
            None, "runas", sys.executable,
            '"%s"' % os.path.abspath(__file__), None, 1)
    else:
        interface()
