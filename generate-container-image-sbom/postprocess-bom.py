#!/usr/bin/env python3
"""Etterbehandler den sammenslåtte container-image-SBOM-en.

Tre ting mangler i BOM-en etter syft og `cyclonedx merge`. Uten dem er den
mindre verdt i Dependency-Track enn komponenttallet gir inntrykk av:

1. AVHENGIGHETSGRAF. Syft lenker aldri image-roten til pakkene sine. De eneste
   kantene den lager er `Go-binær -> modulene den er bygget av`, utledet fra Go
   build-info. Den sier aldri at imaget *inneholder* pakkene. DT roter grafen i
   `metadata.component`, finner ingen `dependsOn`, og viser én node uten barn.
   Da kan ikke et funn knyttes til hvilket image det kom fra, og risk score blir
   ett tall uten attribusjon.

2. CPE PÅ CONTAINER-KOMPONENTENE. Hvert image ligger i BOM-en som en komponent
   av typen `container` med riktig versjon, men uten `purl` og uten `cpe`. DT
   identifiserer komponenter på purl eller cpe, så komponenten er usynlig for
   sårbarhetsanalysen uansett hvor riktig versjonen er. For et container-image
   finnes det ingen meningsfull purl, men det finnes en CPE.

3. RIKTIG `metadata.component`. `cyclonedx merge` arver den fra første input-BOM,
   så en sammenslått BOM over fem images utgir seg for å være det første imaget.

Skriptet leser de usammenslåtte BOM-ene i tillegg til den sammenslåtte, fordi
det kun er der det står hvilke komponenter som hørte til hvilket image. Etter
sammenslåing er den informasjonen borte.

Sammenslåingen gjøres fortsatt av `cyclonedx merge`. Dedupliseringen der er
ikke reimplementert her - vi legger bare på kanter og CPE.
"""
import argparse
import json
import re
import sys

# Selve mappingen ligger i container-cpe-map.json, ikke her. Den er eksplisitt
# og aldri utledet fra image-navnet: en gjettet CPE gir treff som ser troverdige
# ut og ikke blir etterprøvd, og er verre enn ingen dekning.
#
# De to mønstrene under er siste skanse. Treffer de ikke, emitterer vi ingen CPE
# i stedet for en vi ikke kan stå inne for.

VERSJON_OK = re.compile(r"^[0-9][0-9A-Za-z.\-+_]*$")
# CPE 2.3 formatted string krever escaping av en rekke tegn. Vi emitterer
# heller ingen CPE enn en feil en, så vi avviser alt som trenger escaping.
CPE_FELT_OK = re.compile(r"^[A-Za-z0-9._\-]+$")


def normaliser_image_navn(navn):
    """`docker.io/library/busybox` -> `busybox`, `docker.io/prom/x` -> `prom/x`.

    Syft setter navnet på container-komponenten til referansen slik den ble
    skannet, inkludert registry. Mappingen vår er på repository-delen, så den
    ikke må gjentas per registry-alias.
    """
    navn = navn.strip()
    for prefiks in ("docker.io/library/", "index.docker.io/library/", "docker.io/", "index.docker.io/"):
        if navn.startswith(prefiks):
            navn = navn[len(prefiks):]
            break
    # tag og digest hører ikke hjemme i nøkkelen
    navn = navn.split("@", 1)[0]
    if ":" in navn.rsplit("/", 1)[-1]:
        navn = navn.rsplit(":", 1)[0]
    return navn


def normaliser_versjon(versjon):
    """`v3.16.0` -> `3.16.0`. NVD staver versjoner uten v-prefiks.

    Returnerer None for noe som ikke er en versjon, typisk en digest fra en
    referanse pinnet med @sha256. Da skal komponenten ikke ha CPE.
    """
    if not versjon:
        return None
    versjon = versjon.strip()
    if re.match(r"^v[0-9]", versjon):
        versjon = versjon[1:]
    return versjon if VERSJON_OK.match(versjon) else None


def bygg_cpe(vendor_product, versjon):
    if ":" not in vendor_product:
        raise ValueError(f"forventet 'vendor:product', fikk {vendor_product!r}")
    vendor, product = vendor_product.split(":", 1)
    for felt in (vendor, product, versjon):
        if not CPE_FELT_OK.match(felt):
            return None
    return f"cpe:2.3:a:{vendor}:{product}:{versjon}:*:*:*:*:*:*:*"


def les_cpe_mapping(sti, overstyringer):
    mapping = {}
    if sti:
        with open(sti, encoding="utf-8") as f:
            data = json.load(f)
        for nøkkel, verdi in data.items():
            if nøkkel.startswith("_"):  # plass til kommentarer i JSON-fila
                continue
            mapping[normaliser_image_navn(nøkkel)] = verdi
    for linje in overstyringer:
        linje = linje.strip()
        if not linje or linje.startswith("#"):
            continue
        if "=" not in linje:
            raise SystemExit(f"::error::Ugyldig cpe_map-linje (mangler '='): {linje!r}")
        navn, verdi = linje.split("=", 1)
        navn, verdi = navn.strip(), verdi.strip()
        if verdi:
            mapping[normaliser_image_navn(navn)] = verdi
        else:
            # tom verdi = fjern en mapping fra standardlista
            mapping.pop(normaliser_image_navn(navn), None)
    return mapping


# Gjenfinning etter sammenslåing skjer på bom-ref, ikke på (navn, versjon).
# Verifisert mot cyclonedx-cli v0.33.1: merge beholder hver eneste bom-ref
# uendret (0 manglende av 801 på tre images).
#
# (navn, versjon) ble prøvd først og er ubrukelig som identitet: 691 av 800
# komponenter i den sammenslåtte BOM-en deler navn og versjon med en annen
# komponent. Samme Go-modul ligger inne én gang per binær som lenker den, med
# hver sin package-id, både på tvers av images og inne i ett og samme image.
# Oppslag på navn ga derfor kanter til feil image sin kopi, og tallene kollapset
# i dedupliseringen etterpå - alertmanager fikk 127 barn i stedet for 239.
#
# Skulle en framtidig cyclonedx-versjon skrive om bom-ref, faller det ut som
# manglende referanser under og stopper kjøringen. Det er med vilje: stille
# tapte kanter er verre enn en rød bygg.


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--merged", required=True, help="Sammenslått BOM fra cyclonedx merge")
    p.add_argument("--partial", action="append", required=True,
                   help="Usammenslått BOM per image. Kan gjentas.")
    p.add_argument("--root-name", required=True)
    p.add_argument("--root-version", required=True)
    p.add_argument("--cpe-map", help="JSON med {\"image\": \"vendor:product\"}")
    p.add_argument("--cpe-override", action="append", default=[],
                   help="image=vendor:product. Tom verdi fjerner. Kan gjentas.")
    p.add_argument("--output", required=True)
    args = p.parse_args()

    cpe_mapping = les_cpe_mapping(args.cpe_map, args.cpe_override)

    with open(args.merged, encoding="utf-8") as f:
        bom = json.load(f)

    komponenter = bom.setdefault("components", [])
    etter_ref = {k["bom-ref"]: k for k in komponenter if "bom-ref" in k}

    # ---- les image -> komponenter fra de usammenslåtte BOM-ene --------------
    image_refs = []
    kanter_per_image = []
    savnet = []
    for sti in args.partial:
        with open(sti, encoding="utf-8") as f:
            delbom = json.load(f)
        image = (delbom.get("metadata") or {}).get("component")
        if not image:
            raise SystemExit(f"::error::{sti} mangler metadata.component")
        image_ref = image.get("bom-ref")
        if not image_ref:
            raise SystemExit(f"::error::{sti}: metadata.component mangler bom-ref")

        # Ved ett enkelt image kopieres delbom-en rett til 'merged', og da
        # ligger imaget kun i metadata.component og ikke i components.
        truffet = etter_ref.get(image_ref)
        if truffet is None:
            truffet = dict(image)
            komponenter.append(truffet)
            etter_ref[image_ref] = truffet

        barn = []
        for komp in delbom.get("components", []):
            ref = komp.get("bom-ref")
            if not ref:
                continue
            if ref in etter_ref:
                barn.append(ref)
            else:
                savnet.append((sti, komp.get("name"), komp.get("version"), ref))
        image_refs.append(image_ref)
        kanter_per_image.append((image_ref, barn))

        navn = normaliser_image_navn(image.get("name", ""))
        vendor_product = cpe_mapping.get(navn)
        versjon = normaliser_versjon(image.get("version"))
        if vendor_product and versjon:
            cpe = bygg_cpe(vendor_product, versjon)
            if cpe:
                truffet["cpe"] = cpe
                print(f"    cpe  {navn} -> {cpe}")
            else:
                print(f"::warning::Kunne ikke bygge gyldig CPE for {navn} "
                      f"({vendor_product}, {versjon}) - hopper over")
        elif vendor_product and not versjon:
            print(f"::warning::{navn} har mapping, men versjonen "
                  f"{image.get('version')!r} er ikke en versjon - ingen CPE")
        else:
            print(f"    cpe  {navn} -> ingen mapping, ingen CPE")

    if savnet:
        print(f"::error::{len(savnet)} komponenter fra de usammenslåtte BOM-ene finnes "
              "ikke i den sammenslåtte. Da har cyclonedx merge skrevet om bom-ref, og "
              "kantene kan ikke bygges riktig.")
        for sti, navn, versjon, ref in savnet[:10]:
            print(f"::error::  {navn}@{versjon} ({ref}) fra {sti}")
        return 1

    # ---- bygg grafen -------------------------------------------------------
    rot_ref = f"{args.root_name}@{args.root_version}"
    rot = {
        "type": "application",
        "bom-ref": rot_ref,
        "name": args.root_name,
        "version": args.root_version,
    }

    # Syfts egne binær -> modul-kanter skal beholdes. De ligger under imagene
    # og gir grafen et tredje nivå der Go-informasjon finnes.
    samlet = {}
    for oppf in bom.get("dependencies", []):
        ref = oppf.get("ref")
        if ref:
            samlet.setdefault(ref, []).extend(oppf.get("dependsOn", []))
    for image_ref, barn in kanter_per_image:
        samlet.setdefault(image_ref, []).extend(barn)
    samlet.setdefault(rot_ref, []).extend(image_refs)

    gyldige = set(etter_ref) | {rot_ref}
    dinglende = set()
    avhengigheter = []
    for ref in [rot_ref] + image_refs + [r for r in samlet if r not in {rot_ref, *image_refs}]:
        if ref not in samlet:
            continue
        if ref not in gyldige:
            dinglende.add(ref)
            continue
        barn = sorted({r for r in samlet.pop(ref) if r})
        ukjente = [r for r in barn if r not in gyldige]
        dinglende.update(ukjente)
        avhengigheter.append({"ref": ref, "dependsOn": [r for r in barn if r in gyldige]})

    if dinglende:
        print(f"::error::{len(dinglende)} dinglende referanser i avhengighetsgrafen. "
              "Sannsynligvis har cyclonedx merge skrevet om bom-ref.")
        for r in sorted(dinglende)[:10]:
            print(f"::error::  {r}")
        return 1

    bom.setdefault("metadata", {})["component"] = rot
    bom["dependencies"] = avhengigheter

    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(bom, f, indent=2, ensure_ascii=False)

    print(f"==> Rot: {rot_ref} med {len(image_refs)} image(r)")
    for image_ref, barn in kanter_per_image:
        print(f"      {image_ref} -> {len(barn)} komponenter")
    print(f"==> {len(komponenter)} komponenter, {len(avhengigheter)} avhengighetsoppføringer")
    return 0


if __name__ == "__main__":
    sys.exit(main())
