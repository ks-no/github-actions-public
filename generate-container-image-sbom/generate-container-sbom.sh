#!/usr/bin/env bash
# Skanner ett eller flere container-images med Syft og slår BOM-ene sammen
# til ett enkelt CycloneDX-dokument med cyclonedx-cli.
#
# Hvorfor sammenslåing før opplasting i stedet for flere opplastinger til
# samme DT-prosjekt: Dependency-Track reconciler komponentlisten til et
# prosjekt+versjon ved hver BOM-opplasting - den andre opplastingen ville
# overskrevet komponentene fra den første, ikke supplert dem.
set -euo pipefail

IMAGE_REFS="${IMAGE_REFS:?IMAGE_REFS må være satt}"
OUTPUT_BOM_NAME="${OUTPUT_BOM_NAME:-container-images-bom}"
SYFT_VERSION="${SYFT_VERSION:?SYFT_VERSION må være satt}"
CYCLONEDX_CLI_VERSION="${CYCLONEDX_CLI_VERSION:?CYCLONEDX_CLI_VERSION må være satt}"

# Rotnoden i avhengighetsgrafen. Default er repoet og commit-en, men kallere som
# har et meningsfullt versjonsnummer - typisk chart-versjonen - bør sende det
# inn, siden det er dette som vises som rot i Dependency-Track.
ROOT_NAME="${ROOT_NAME:-${GITHUB_REPOSITORY##*/}}"
ROOT_VERSION="${ROOT_VERSION:-${GITHUB_SHA:0:7}}"
CPE_MAP="${CPE_MAP:-}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

WORKDIR="$(mktemp -d)"
trap 'rm -rf "$WORKDIR"' EXIT
mkdir -p "$WORKDIR/bin"
export PATH="$WORKDIR/bin:$PATH"

echo "==> Installerer syft ${SYFT_VERSION}"
# curl henter installeringsskriptet fra versjon 1.52.0, som samsvarer med SYFT_VERSION satt i ./action.yml
curl -sSfL https://raw.githubusercontent.com/anchore/syft/02ba369d13b4248395b20a504eca94b0cab564d8/install.sh \
  | sh -s -- -b "$WORKDIR/bin" "$SYFT_VERSION"

echo "==> Installerer cyclonedx-cli ${CYCLONEDX_CLI_VERSION}"
curl -sSfL -o "$WORKDIR/bin/cyclonedx" \
  "https://github.com/CycloneDX/cyclonedx-cli/releases/download/${CYCLONEDX_CLI_VERSION}/cyclonedx-linux-x64"
chmod +x "$WORKDIR/bin/cyclonedx"

# Dedupliser og fjern tomme linjer
mapfile -t REFS < <(printf '%s\n' "$IMAGE_REFS" | sed '/^[[:space:]]*$/d' | sort -u)

if [[ ${#REFS[@]} -eq 0 ]]; then
  echo "::error::Ingen image-referanser i IMAGE_REFS - ingenting å skanne"
  exit 1
fi

echo "==> Skanner ${#REFS[@]} unike image(r):"
printf '    - %s\n' "${REFS[@]}"

# CycloneDX-spec-versjon pinnet eksplisitt til 1.5 (samme versjon
# cyclonedx-maven-plugin allerede produserer i den fungerende Maven-SBOM-
# flyten). Syft v1.52.0 outputter 1.7 som standard, og `cyclonedx merge`
# skriver alltid ut i SIN EGEN versjon uavhengig av input - uten denne
# pinningen endte alt opp som 1.7, som Dependency-Track-instansen ikke
# forstår: opplastingen rapporterte suksess og prosjektet ble opprettet,
# men den asynkrone BOM-prosesseringen fant 0 komponenter.
CYCLONEDX_SPEC_VERSION="1.5"

# Dropp pakker uten versjon i stedet for Syfts standard, som er å stubbe dem
# med strengen "UNKNOWN". En versjonsløs komponent kan ikke matches mot et
# CVE-versjonsintervall, så Dependency-Track faller tilbake til å matche kun på
# produktnavn - og da treffer hele den historiske CVE-katalogen for produktet.
#
# Konkret eksempel: Grafana bygger binæren sin fra en VCS-utsjekk i stedet for
# en publisert modulversjon, så Go skriver "(devel)" i build-infoen og Syft
# normaliserer det til "UNKNOWN". Resultatet i DT var CVE-er fra 2018 og 2019
# mot grafana:12.4.12, bekreftet mot NVD at de gjelder Grafana 2.x-6.x.
#
# Målt på docker.io/grafana/grafana:12.4.12: 32 av 1526 komponenter hadde purl
# uten brukbar versjon. Med drop blir det 0, og de 926 filoppføringene er
# urørt siden de ikke har purl og dermed ikke regnes som pakker.
#
# Merk: Syft dropper allerede navnløse pakker som standard (missing-name:
# drop). Dette er samme prinsipp anvendt på versjon.
#
# Ikke bytt dette mot SYFT_GOLANG_MAIN_MODULE_VERSION_FROM_CONTENTS=true. Den
# ser ut som den riktige fiksen, men gjetter: for grafana:12.4.12 utledet den
# v3.53.3 fra en tilfeldig streng i binæren. En feil versjon er verre enn
# ingen, fordi treffene da ser troverdige ut.
export SYFT_COMPLIANCE_MISSING_VERSION=drop

PARTIAL_FILES=()
i=0
for ref in "${REFS[@]}"; do
  i=$((i + 1))
  partial="$WORKDIR/partial-${i}.cdx.json"
  echo "==> [$i/${#REFS[@]}] syft scan ${ref}"
  syft scan "registry:${ref}" -o "cyclonedx-json@${CYCLONEDX_SPEC_VERSION}=${partial}"
  PARTIAL_FILES+=("$partial")
done

mkdir -p "$WORKDIR/out"
MERGED_FILE="$WORKDIR/out/${OUTPUT_BOM_NAME}.json"

if [[ ${#PARTIAL_FILES[@]} -eq 1 ]]; then
  echo "==> Kun ett image - ingen sammenslåing nødvendig"
  cp "${PARTIAL_FILES[0]}" "$MERGED_FILE"
else
  echo "==> Slår sammen ${#PARTIAL_FILES[@]} BOM-er med cyclonedx-cli"
  cyclonedx merge \
    --input-files "${PARTIAL_FILES[@]}" \
    --output-file "$MERGED_FILE" \
    --output-format json \
    --output-version "v${CYCLONEDX_SPEC_VERSION//./_}"
fi

# Etterbehandling: avhengighetsgraf, CPE på container-komponentene og riktig
# metadata.component. Se postprocess-bom.py for hvorfor hver av dem trengs.
#
# De usammenslåtte BOM-ene må sendes med: det er kun der det står hvilke
# komponenter som hørte til hvilket image. Etter sammenslåing er den
# informasjonen borte, og da kan ikke et funn attribueres til et image.
echo "==> Etterbehandler BOM-en"
POSTPROCESSED_FILE="$WORKDIR/out/${OUTPUT_BOM_NAME}-final.json"
CPE_ARGS=()
if [[ -n "$CPE_MAP" ]]; then
  while IFS= read -r linje; do
    [[ -z "${linje// }" ]] && continue
    CPE_ARGS+=(--cpe-override "$linje")
  done <<< "$CPE_MAP"
fi
python3 "${SCRIPT_DIR}/postprocess-bom.py" \
  --merged "$MERGED_FILE" \
  --root-name "$ROOT_NAME" \
  --root-version "$ROOT_VERSION" \
  --cpe-map "${SCRIPT_DIR}/container-cpe-map.json" \
  --output "$POSTPROCESSED_FILE" \
  "${CPE_ARGS[@]+"${CPE_ARGS[@]}"}" \
  "${PARTIAL_FILES[@]/#/--partial=}"

# Flytt resultatet ut av $WORKDIR (som slettes av trap) til RUNNER_TEMP
FINAL_FILE="${RUNNER_TEMP:-/tmp}/${OUTPUT_BOM_NAME}.json"
cp "$POSTPROCESSED_FILE" "$FINAL_FILE"

echo "bom_file=${FINAL_FILE}" >> "$GITHUB_OUTPUT"
echo "==> Skrev ${FINAL_FILE}"
