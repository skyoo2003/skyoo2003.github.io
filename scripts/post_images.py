#!/usr/bin/env python3
"""Draw the share images static/images/posts/<slug>.<ko|en>.png.

Usage: python3 scripts/post_images.py [slug ...]   (needs rsvg-convert and magick)

The slug is the post's file name without the language suffix. Each image is a quiet flat color,
the post's topic in a few words, and one public domain drawing from scripts/post_art (credits in
SOURCES.md there). Disqus prints a white title over the lower half of the card, so the words stay
above y=320 and only the drawing may sit under it.
"""

import pathlib
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor

ART = pathlib.Path(__file__).resolve().parent / "post_art"
OUT = pathlib.Path(__file__).resolve().parent.parent / "static/images/posts"
W, H = 1200, 630
SCALE = 2  # output pixels per layout unit, so high-density screens do not enlarge the image
BORDER = 12
FONT = "Apple SD Gothic Neo"

# Series: label, ground color, drawing color. The drawing's lines use the ground color.
JAVA = ("JAVA", "#37302a", "#bbb5b0")
ANSIBLE = ("ANSIBLE", "#3a2b2e", "#bdb2b0")
ACOR = ("ACOR", "#253342", "#adbac6")
KVS = ("KVS", "#223637", "#aabbbc")
DEVCLOUD = ("DEVCLOUD", "#322d40", "#b7b3c4")
LOCITE = ("LOCITE", "#28352d", "#aebbb4")
GO = ("GO", "#223637", "#aabbbc")
TOOLS = ("TOOLS", "#2d3137", "#b3b7bd")


def run(*args, stdin=None):
    return subprocess.run([str(a) for a in args], input=stdin, stdout=subprocess.PIPE, check=True).stdout


def size_of(png):
    return [int(n) for n in run("magick", "identify", "-format", "%w %h", png).split()]


def svg(body, out):
    doc = f'<svg xmlns="http://www.w3.org/2000/svg" width="{W * SCALE}" height="{H * SCALE}" viewBox="0 0 {W} {H}">{body}</svg>'
    out.write_bytes(run("rsvg-convert", stdin=doc.encode()))
    return out


def art(
    name,
    cx=950,
    cy=325,
    w=400,
    h=440,
    crop=None,
    erase=(),
    rot=0,
    flip=False,
    gap=4,
    solid=False,
    holes=(),
    seal=(),
    swap=False,
):
    """One drawing, fitted into a w x h box centered on (cx, cy).

    crop, erase: boxes as fractions of the drawing. holes: points inside the outline to leave
    unfilled. seal: lines that close an open outline so the fill stays in. gap: largest break in
    the outline, in pixels, to bridge. solid: fill the whole box. swap: light lines and no fill.
    """
    return dict(locals())


def line_art(a, out, scale):
    """Crop, erase and resize the source drawing, black on white with hard edges."""
    src = ART / f"{a['name']}.png"
    w, h = size_of(src)
    ops = ["-colorspace", "Gray", "-fill", "white"]
    for x0, y0, x1, y1 in a["erase"]:
        ops += ["-draw", f"rectangle {x0 * w},{y0 * h} {x1 * w},{y1 * h}"]
    if a["crop"]:
        x0, y0, x1, y1 = a["crop"]
        ops += ["-crop", f"{int((x1 - x0) * w)}x{int((y1 - y0) * h)}+{int(x0 * w)}+{int(y0 * h)}", "+repage"]
    if a["flip"]:
        ops += ["-flop"]
    run(
        "magick",
        src,
        *ops,
        "-resize",
        f"{a['w'] * scale}x{a['h'] * scale}",
        "-level",
        "35%,65%",
        "-bordercolor",
        "white",
        "-border",
        BORDER * scale,
        out,
    )


def silhouette(a, gray, out):
    """White where the fill color goes: everything a flood from the corner cannot reach."""
    w, h = size_of(gray)
    if a["solid"]:
        run("magick", "-size", f"{w}x{h}", "xc:white", out)
        return
    ops = ["-stroke", "black", "-strokewidth", "4"]
    for line in a["seal"]:
        x0, y0, x1, y1 = [BORDER + v * (side - 2 * BORDER) for v, side in zip(line, (w, h, w, h))]
        ops += ["-draw", f"line {x0},{y0} {x1},{y1}"]
    ops += ["-stroke", "none", "-threshold", "62%", "-negate", "-morphology", "Close", f"Disk:{a['gap']}", "-negate"]
    ops += ["-type", "TrueColor", "-fill", "red", "-draw", "color 0,0 floodfill"]
    for x, y in a["holes"]:
        ops += ["-draw", f"color {x * w},{y * h} floodfill"]
    ops += ["-fill", "white", "+opaque", "red", "-fill", "black", "-opaque", "red"]
    run("magick", gray, *ops, "-morphology", "Erode", "Disk:1", "-colorspace", "Gray", out)


def plate(a, ground, tint, tmp, i):
    """Print one drawing and return (file, x, y)."""
    gray, mask, layer = (tmp / f"{kind}{i}.png" for kind in ("gray", "mask", "layer"))
    line_art(a, gray, SCALE)
    w, h = size_of(gray)

    def stencil(color, *shape):
        return [
            "(",
            "-size",
            f"{w}x{h}",
            f"xc:{color}",
            *shape,
            "-alpha",
            "off",
            "-compose",
            "CopyOpacity",
            "-composite",
            ")",
            "-compose",
            "Over",
            "-composite",
        ]

    ops = []
    if not a["swap"]:
        # The gap, hole and seal values are in layout units, so find the outline at that size.
        small = tmp / f"small{i}.png"
        line_art(a, small, 1)
        silhouette(a, small, mask)
        run("magick", mask, "-resize", f"{w}x{h}!", "-level", "35%,65%", mask)
        ops += stencil(tint, mask)
    ops += stencil(tint if a["swap"] else ground, "(", gray, "-negate", ")")
    run(
        "magick",
        "-size",
        f"{w}x{h}",
        "xc:none",
        *ops,
        "-background",
        "none",
        "-rotate",
        a["rot"],
        "+repage",
        f"PNG32:{layer}",
    )
    w, h = size_of(layer)
    return layer, round(a["cx"] * SCALE - w / 2), round(a["cy"] * SCALE - h / 2)


def build(slug):
    (label, ground, tint), words, layers = POSTS[slug]
    with tempfile.TemporaryDirectory() as t:
        tmp = pathlib.Path(t)
        base = [svg(f'<rect width="{W}" height="{H}" fill="{ground}"/>', tmp / "ground.png")]
        for i, layer in enumerate(layers):
            if isinstance(layer, str):
                png, x, y = svg(layer.format(ground=ground, tint=tint), tmp / f"svg{i}.png"), 0, 0
            else:
                png, x, y = plate(layer, ground, tint, tmp, i)
            base += [png, "-geometry", f"{x:+d}{y:+d}", "-composite"]
        for lang, lines in words.items():
            text = (
                f'<text x="80" y="104" font-size="28" font-weight="700" letter-spacing="4" fill="{tint}">{label}</text>'
            )
            for i, line in enumerate(lines.split("\n")):
                line = line.replace("&", "&amp;").replace("<", "&lt;")
                text += f'<text x="76" y="{200 + i * 96}" font-size="80" font-weight="800" letter-spacing="-2" fill="#fff">{line}</text>'
            text = svg(f'<g font-family="{FONT}">{text}</g>', tmp / f"{lang}.png")
            run(
                "magick",
                *base,
                text,
                "-geometry",
                "+0+0",
                "-composite",
                "-strip",
                "+dither",
                "-colors",
                "64",
                f"PNG8:{OUT / slug}.{lang}.png",
            )


POSTS = {
    "introduction-to-java8": (JAVA, {"ko": "Java 8\n살펴보기", "en": "A look at\nJava 8"}, [art("cup", swap=True)]),
    "java8-lambda-expression": (
        JAVA,
        {"ko": "Java 8\n람다 표현식", "en": "Java 8 lambda\nexpressions"},
        [
            art("cup", swap=True),
            '<text x="905" y="395" font-family="Rockwell" font-weight="700" font-size="190" text-anchor="middle" fill="{tint}">λ</text>',
        ],
    ),
    "ansible-galaxy-mng-dep-from-git-repo": (
        ANSIBLE,
        {"ko": "Git 저장소로\nRole 관리하기", "en": "Roles from\na Git repo"},
        [art("radio-telescope")],
    ),
    "ansible-module-develop": (
        ANSIBLE,
        {"ko": "커스텀 모듈\n개발하기", "en": "Writing a\ncustom module"},
        [art("monkey-wrench", w=460, seal=[(0.02, 0.4, 0.1, 0.28), (0.1, 0.28, 0.18, 0.16)])],
    ),
    "introduction-to-ansible-callback-plugin": (
        ANSIBLE,
        {"ko": "Callback\nPlugin 소개", "en": "Callback\nplugins"},
        [art("boomerang2")],
    ),
    "ansible-molecule": (
        ANSIBLE,
        {"ko": "Molecule로\n테스트하기", "en": "Testing with\nMolecule"},
        [art("molecule-2")],
    ),
    "ansible-molecule-with-kind": (
        ANSIBLE,
        {"ko": "Molecule과\nKIND", "en": "Molecule\nwith KIND"},
        [art("frigate-ship", gap=5)],
    ),
    "what-is-alternatives-command": (
        TOOLS,
        {"ko": "alternatives\n명령어", "en": "The alternatives\ncommand"},
        [art("frog-switch-railway-track", swap=True)],
    ),
    "manage-python-using-pyenv": (
        TOOLS,
        {"ko": "pyenv로 파이썬\n버전 관리하기", "en": "Python versions\nwith pyenv"},
        [art("cobra-african")],
    ),
    "various-terminology": (TOOLS, {"ko": "현업에서 쓰는\n용어 정리", "en": "Workplace\nterms"}, [art("parrot")]),
    "introducing-acor": (
        ACOR,
        {"ko": "Redis 기반\nAho-Corasick", "en": "Aho-Corasick\non Redis"},
        [art("web", swap=True)],
    ),
    "acor-v0.1.0": (
        ACOR,
        {"ko": "v0.1.0\nGo modules 전환", "en": "v0.1.0\nGo modules"},
        [art("hermitcrab2", w=440, holes=[(0.3, 0.2)])],
    ),
    "acor-v0.2.0": (
        ACOR,
        {"ko": "v0.2.0\n표준 프로젝트 구조", "en": "v0.2.0\nStandard layout"},
        [art("skeleton-human", crop=(0, 0, 1, 0.42))],
    ),
    "acor-v0.3.0": (
        ACOR,
        {"ko": "v0.3.0\n매칭 위치 찾기", "en": "v0.3.0\nMatch positions"},
        [
            art(
                "index-finger-pointing",
                w=440,
                crop=(0.06, 0.1, 0.66, 0.75),
                erase=[(0.545, 0.325, 1, 1)],
                seal=[(0.045, 0.1, 0.07, 0.7)],
                gap=5,
            )
        ],
    ),
    "acor-distributed-cache-invalidation": (
        ACOR,
        {"ko": "로컬 캐시\n무효화하기", "en": "Local cache\ninvalidation"},
        [art("pocketwatch")],
    ),
    "acor-measured-performance": (
        ACOR,
        {"ko": "ACOR 매칭\n성능 측정하기", "en": "Measuring ACOR\nmatch speed"},
        [
            art(
                "micrometer",
                w=460,
                h=460,
                gap=5,
                holes=[(0.56, 0.6)],
                seal=[(0.895, 0.22, 0.86, 0.5), (0.11, 0.6, 0.14, 0.76), (0.19, 0.83, 0.31, 0.9)],
            )
        ],
    ),
    "acor-schema-v2-migration": (
        ACOR,
        {"ko": "스키마 V2로\n옮기기", "en": "Migrating to\nschema V2"},
        [art("goose")],
    ),
    "acor-v3-versioned-dictionaries": (
        ACOR,
        {"ko": "버전이 있는\n100만 키워드 사전", "en": "Versioned\ndictionaries"},
        [art("african-elephant", w=430, gap=6)],
    ),
    "acor-unicode-bounded-rewrite": (
        ACOR,
        {"ko": "Unicode\n마스킹", "en": "Unicode\nmasking"},
        [art("noh-mask", crop=(0, 0.08, 1, 1), seal=[(0.46, 0, 0.54, 0)])],
    ),
    "acor-v3-scrape-metrics": (
        ACOR,
        {"ko": "Prometheus\n메트릭 고치기", "en": "Fixing stale\nPrometheus data"},
        [art("sloth", w=440, holes=[(0.38, 0.35), (0.55, 0.4), (0.73, 0.25)])],
    ),
    "kvs-intro": (KVS, {"ko": "Key-Value 스토어\n내부 구조", "en": "Inside a\nkey-value store"}, [art("safe", w=430)]),
    "kvs-append-log-raft": (
        KVS,
        {"ko": "Append Log와\nRaft", "en": "Append log\nand Raft"},
        [art("raft-2", cx=930, cy=400, w=500, gap=3)],
    ),
    "kvs-resp2-server-lua": (KVS, {"ko": "RESP2 서버와\nLua", "en": "RESP2 server\nand Lua"}, [art("moon", gap=8)]),
    "go-v1-compatibility-promise": (
        GO,
        {"ko": "v1 호환성을\nCI로 지키기", "en": "Checking v1\ncompatibility"},
        [art("gopher", w=460)],
    ),
    "kvs-fsync-raft-performance": (
        KVS,
        {"ko": "GET은 빠른데\n서버는 느리다", "en": "Fast GETs,\nslow server"},
        [
            art(
                "tortoise",
                w=440,
                erase=[(0.4, 0.88, 0.7, 1), (0, 0.8, 0.12, 1), (0.86, 0.85, 1, 1)],
                seal=[(0.41, 0.085, 0.53, 0.028), (0.53, 0.028, 0.6, 0.015), (0.6, 0.015, 0.72, 0.035)],
            )
        ],
    ),
    "local-aws-emulator-boto3-compatibility": (
        DEVCLOUD,
        {"ko": "로컬 AWS와\nboto3 호환성", "en": "boto3 support\nin local AWS"},
        [
            art(
                "chameleon",
                w=460,
                holes=[(0.3, 0.6), (0.5, 0.52)],
                erase=[
                    (0.64, 0, 0.79, 0.28),
                    (0.93, 0.35, 1, 1),
                    (0, 0.65, 0.1, 0.73),
                    (0.575, 0.735, 1, 1),
                    (0.64, 0.685, 0.8, 1),
                    (0.46, 0.745, 0.525, 1),
                ],
                seal=[(0.1, 0.84, 0.14, 0.92)],
            )
        ],
    ),
    "smithy-codegen-aws-services": (
        DEVCLOUD,
        {"ko": "Smithy로\nAWS 서비스 생성", "en": "AWS services\nfrom Smithy"},
        [art("anvil", w=430, swap=True)],
    ),
    "devcloud-generic-crud-engine": (
        DEVCLOUD,
        {"ko": "Generic CRUD\n엔진", "en": "Generic CRUD\nengine"},
        [art("octopus")],
    ),
    "devcloud-fidelity-manifest-coverage": (
        DEVCLOUD,
        {"ko": "431개 서비스\n지원 범위 세기", "en": "Coverage across\n431 services"},
        [art("abacus", w=440, crop=(0, 0.05, 1, 0.8))],
    ),
    "devcloud-release-pitfalls": (
        DEVCLOUD,
        {"ko": "테스트는 통과,\n실행은 실패", "en": "Tests passed,\nbinary crashed"},
        [art("dodo-2")],
    ),
    "devcloud-dynamodb-expressions": (
        DEVCLOUD,
        {"ko": "DynamoDB\n표현식 해석하기", "en": "Parsing DynamoDB\nexpressions"},
        [art("hieroglyphs", h=440, crop=(0.128, 0.09, 0.388, 0.52), solid=True)],
    ),
    "devcloud-sqs-message-lifecycle": (
        DEVCLOUD,
        {"ko": "SQS 메시지의\n수명 주기", "en": "SQS message\nlifecycle"},
        [art("homing-pigeon")],
    ),
    "korean-full-text-search-sqlite-fts5": (
        LOCITE,
        {"ko": "SQLite FTS5로\n한국어 검색하기", "en": "Korean search\nwith SQLite FTS5"},
        [art("hunmin", w=340, h=440, crop=(0.24, 0.13, 0.62, 0.44), solid=True)],
    ),
    "sqlcipher-vector-search-page-cache": (
        LOCITE,
        {"ko": "SQLCipher 벡터\n검색 10배 빠르게", "en": "SQLCipher vector\nsearch 10x faster"},
        [
            art(
                "padlock-2",
                swap=True,
                crop=(0.05, 0.1, 0.77, 0.96),
                erase=[
                    (0, 0, 0.175, 0.49),
                    (0, 0, 0.115, 0.56),
                    (0, 0, 0.29, 0.335),
                    (0, 0, 0.355, 0.24),
                    (0, 0, 1, 0.12),
                    (0.76, 0, 1, 1),
                    (0.54, 0.905, 0.6, 1),
                ],
            )
        ],
    ),
    "rag-where-answers-get-lost": (
        LOCITE,
        {"ko": "RAG 답변은\n어디서 사라지나", "en": "Where RAG\nloses answers"},
        [art("mazes-in-garden", w=400, solid=True)],
    ),
    "coreml-cache-ocr-results": (
        LOCITE,
        {"ko": "같은 빌드,\n다른 OCR 결과", "en": "Same build,\ndifferent OCR"},
        [art("spectacles", w=440)],
    ),
    "airgap-tla-plus-race": (
        LOCITE,
        {"ko": "TLA+로 찾은\n경쟁 조건", "en": "A race condition\nfound with TLA+"},
        [art("cage", cx=860, w=250, h=360), art("hummingbird", cx=1075, cy=215, w=190)],
    ),
    "acor-cluster-reload-default": (
        ACOR,
        {"ko": "기본값 때문에\n길어진 장애", "en": "A default that\nslowed recovery"},
        [art("hourglass", swap=True)],
    ),
    "acor-lost-replies-late-scripts": (
        ACOR,
        {"ko": "재시도가 깨뜨린\nLua 스크립트", "en": "Retries that broke\nLua scripts"},
        [art("snail", w=460)],
    ),
    "kvs-large-write-stops-raft": (
        KVS,
        {"ko": "클러스터를 멈춘\n쓰기 하나", "en": "The write that\nstopped a cluster"},
        [art("whale", cx=930, w=460)],
    ),
    "kvs-shared-flush": (KVS, {"ko": "fsync 한 번을\n나눠 쓰기", "en": "Sharing one\nfsync"}, [art("funnel")]),
    "kvs-torn-write-or-damage": (
        KVS,
        {"ko": "잘린 로그와\n손상된 로그", "en": "Torn write\nor damage?"},
        [art("scissors")],
    ),
    "kvs-restarted-node-answered-zero": (
        KVS,
        {"ko": "재시작한 노드의\nDBSIZE 0", "en": "DBSIZE 0 after\na restart"},
        [art("owl")],
    ),
    "devcloud-200-but-wrong": (
        DEVCLOUD,
        {"ko": "200인데\n틀렸다", "en": "200\nbut wrong"},
        [art("thermometer", erase=[(0.24, 0, 0.73, 1), (0, 0.95, 1, 1)])],
    ),
    "devcloud-exhaustive-interleavings": (
        DEVCLOUD,
        {"ko": "실행 순서를\n모두 돌려 보기", "en": "Testing every\npossible order"},
        [art("dice", swap=True)],
    ),
    "devcloud-sqlite-in-go": (
        DEVCLOUD,
        {"ko": "Go와 SQLite\n기본값 바꾸기", "en": "SQLite defaults\nto change in Go"},
        [art("valve", w=460)],
    ),
    "devcloud-file-and-metadata": (
        DEVCLOUD,
        {"ko": "파일과 DB를\n함께 바꾸기", "en": "A file and a DB,\none commit"},
        [art("frog-switch-railway-track", swap=True)],
    ),
    "locite-copied-file-weak-evidence": (
        LOCITE,
        {"ko": "파일을 복사하자\n사라진 답", "en": "Copied files,\nlost answers"},
        [art("penguin", cx=865, w=230, h=360, swap=True), art("penguin", cx=1055, w=230, h=360, swap=True)],
    ),
    "locite-fixing-the-eval-set": (
        LOCITE,
        {"ko": "RAG 평가셋의\n버그 고치기", "en": "Fixing bugs in a\nRAG eval set"},
        [art("balance", w=460, swap=True)],
    ),
    "locite-broken-pdf-text-layer": (
        LOCITE,
        {"ko": "검색되지 않는\nPDF 찾기", "en": "PDFs that search\ncannot find"},
        [art("typewriter", w=430)],
    ),
}


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(5) as pool:
        list(pool.map(build, sys.argv[1:] or POSTS))


if __name__ == "__main__":
    main()
