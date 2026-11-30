# Azure'i demo

Valikuline, isiklikuks kasutamiseks mõeldud serverless-käitusvariant. Ei asenda
kohalikku ega Cloudflare'i paigaldust. Rakenduse ja salvestuste ligipääs jääb
parooli taha; Blob-konteiner pole avalik. Podcasti-feed kasutab olemasolevat
salajast võtit. Ära jaga aadresse, paroole ega salvestusi.

## Ülesehitus ja hind

- **Functions Flex Consumption:** sama veebiliides, sama HTTP API ning iga minuti
  järel käivitatav ajastaja. Always Ready pole lubatud. Eraldi Static Web Appi
  pole sama päritolu ja lihtsama autentimise tõttu vaja.
- **Container Apps Job:** olemasolev Python/FFmpeg salvestab ühe saateosa ja lõpetab.
  0,25 vCPU, 0,5 GiB mälu; automaatseid korduskatseid pole.
- **Blob Storage Hot LRS:** konfiguratsioon, saatekava, MP3-d ja jagatud tööolek.
  Salvestusõigused tulevad managed identity kaudu, kontovõtmeid pole.
- **Tasuta väline konteineriregister:** avalik GHCR/Docker Hubi tõmmis sisaldab
  ainult koodi, mitte seadistust. Tasulist Azure Container Registryt ei looda.

North Europe'i 2026-11 hinnakirja järgi mahub ligikaudu neli salvestustundi
päevas väikseima job'i puhul kuistesse tasuta arvutusmahtudesse; väikese
arhiivi, API ja abisalvestusega on demo eelarve suurusjärgus **1–3 eurot kuus,
käibemaksuta**. Käivitusajad, varuga salvestamine, samaaegsed saated ja mujal
kasutatud tasuta mahud muudavad hinda. See pole kululimiit ega nullarve garantii.
Azure Monitori tasulist logimahutit ja App Insightsi ei looda.

## Eeldused

- Azure'i tellimus, õigus luua ressursse ja RBAC rolle eraldi ressursigrupis.
- Azure CLI, Bicep (`az bicep install`), Python 3.12+ ning töötav Docker Engine.
- Õigus avaldada oma koodi sisaldav avalik konteineritõmmis tasuta registris.
- Terminalis valitud isiklik Azure'i tellimus:

  ```sh
  az login --use-device-code
  az account set --subscription "ISIKLIKU-TELLIMUSE-NIMI-VÕI-ID"
  az account show --query "{name:name,state:state}" -o table
  ```

Seadmekoodi leht ava isikliku brauseriprofiiliga. Töö- ja isikliku CLI oleku
eraldamiseks saab enne käske määrata `AZURE_CONFIG_DIR` teise kataloogi.
Paigaldaja kasutab sama terminali konfiguratsiooni ega vali tellimust ise.

## Paigaldus

Käivita käsud repositooriumi juurkaustas. Asenda `KASUTAJA` oma registrikontoga
ja kasuta iga versiooni jaoks uut tõmmisetähist, mitte `latest`.

```sh
docker build --platform linux/amd64 -f deploy/azure/Dockerfile -t ghcr.io/KASUTAJA/raadio-azure:demo-1 .
docker login ghcr.io
docker push ghcr.io/KASUTAJA/raadio-azure:demo-1
```

GHCR-is peab paketi nähtavus olema **Public**, et Azure saaks selle võtmeteta
alla laadida. `docker login` saladus sisesta terminalis; ära pane tokenit
käsureale, koodi ega vestlusesse. Võid kasutada ka Docker Hubi või olemasolevat
sobivat registrit. Paigaldaja ei ehita ega avalda tõmmist sinu eest.

```sh
python3 deploy/azure/deploy.py \
  --resource-group rg-raadio-demo \
  --location northeurope \
  --image ghcr.io/KASUTAJA/raadio-azure:demo-1
```

Paigaldaja näitab aktiivset tellimust, küsib selle nimega kinnitust ja vähemalt
16-märgilist veebiparooli. Parool ei ilmu käsurea argumentidesse ega reposse;
ajutine parameetrifail kustutatakse protsessi lõpus. Kasutajanimi on vaikimisi
`raadio`, seda muudab `--user`.

Ajutise demo jaoks lubab `--allow-weak-demo-password` vähemalt neljamärgilist
parooli. Avaliku aadressi puhul on see ebaturvaline; kasuta erandit ainult
teadlikult ja muuda parool või eemalda demo pärast katset. Vaikimisi nõutakse
endiselt vähemalt 16 märki. Automatiseerimisel saab kasutada `--password-stdin`
(ära pane parooli käsurea argumendiks) ja `--confirm-subscription` täpse
tellimuse nimega; vale tellimuse korral ei tehta muudatusi.

Luuakse eraldi ressursigrupp, Storage konto, managed identity, RBAC rollid,
Consumption-keskkond ja job ning Flex Consumption funktsioonirakendus.
Funktsioonide sõltuvused ehitatakse Azure'is. Windowsi Azure CLI-d WSL-ist
kasutades teisendab paigaldaja kohalikud failiteed Windowsi kujule.

Ajastaja roll on määratud ainult loodud salvestustöö ressursile. Lisaks lugemis-
ja käivitamisõigusele vajab see `Microsoft.App/jobs/write` õigust: Azure nõuab seda
ka ühe käivituse keskkonnamuutuja (`RAADIO_JOB_KEY`) muutmiseks. Teiste tööde ega
ressursside muutmise õigust see rollimäärang ei anna.

Kui paigaldus ebaõnnestub, **võivad juba loodud ressursid alles jääda**.
Vaata ressursigrupi Deployments ja funktsioonirakenduse Deployment Centeri vigu.
Paigaldaja korduskäivitamine sama ressursigrupi ja asukohaga uuendab samu ressursse.
Edukas failide üleslaadimine ei tõenda töötavat rakendust: paigaldaja kontrollib
ka tegeliku veebilehe ja API vastust ning sisselogimata päringu 401 vastust.

## Demo kontroll

1. Ava väljastatud HTTPS-aadress ja logi sisse. Ilma paroolita peab leht andma 401.
2. Oota esimest saatekava uuendust; see võib külmkäivituse tõttu võtta mõne minuti.
3. Vali jaam ja **Salvesta kohe**. Käivitus võib võtta paar minutit.
4. Mõne minuti pärast proovi poolelioleva salvestuse kuulamist ja **Lõpeta kohe**.
5. Kontrolli valmis MP3 kuulamist, kerimist, faili allalaadimist ja telefoni
   offline-laadimist. Audio suunatakse kahetunnise ainult lugemist lubava SAS-iga
   privaatsesse Blobi, mis teenindab `Range`-päringuid.
6. Lisa lühike taimer ja kontrolli ajastatud salvestust. Ajavöönd on
   `Europe/Tallinn`, sõltumata Functions-hosti UTC kellaajast.
7. Soovi korral kontrolli lukustamist ja privaatset podcasti-feedi.

## Erinevused ja piirangud

- Ajastaja töötab kord minutis, mitte iga 20 sekundi järel. Planeeritud salvestuse
  konteiner käivitatakse kuni kaks minutit enne tavalist eelsalvestuse aega.
  Külmkäivitus pole täpse algushetke garantii; see on demo, mitte katkestusteta
  salvestusteenus. Kohe salvestamise ja peatamise viivitus võib erineda kohalikust.
- Tööreserveering luuakse Blobis atomaarse `overwrite=False` kirjutusega.
  Rendilukud väldivad kattuvaid ajastajaid ja töötajaid; südamerütm uueneb 20 s järel.
  ARM-käivituse ebaselge vea korral uut tööd automaatselt ei käivitata, et vältida
  topeltsalvestusi. Olek `uncertain` vajab Azure'i job-execution'ite kontrolli.
- `status.json` uueneb kord minutis. Üle viie minuti vaikiva töötaja kohta
  näidatakse viga. Platvormi restart võib salvestust katkestada; olemasolev
  live-failide päästmine töötab perioodilise koristuse ajal.
- Säilituse koristus ja kirjelduste värskendus tehakse kord 30 minuti jooksul.
  Lukustamine, saatepäevade arvestus ja vaikimisi 14-päevane säilitus säilivad.
- ERR-i kava tuuakse endiselt kasutaja brauserist järjehoidjaga. Kaitsetest ei mööduta.
- Väikseima job'i jõudlus tuleb päris vooga kinnitada. Vajadusel muuda malli CPU
  väärtuseks 0,5 ja mälu `1Gi`; see suurendab kulu. Üks käivitus võib kesta kuni
  kaks tundi, pikad saated jagatakse olemasoleva loogikaga tunniosadeks.
- Veebiliides on sama, kuid Azure'i paigaldust uuendatakse selle paigaldajaga,
  mitte kohaliku `raadio update` käsuga. Automaatne upstream-uuendusteade on välja lülitatud.
- Avalik lähtekood või tõmmis ei tähenda avalikke salvestusi. Blobi CORS lubab
  üksnes lugemismeetodeid; ligipääs vajab endiselt kehtivat SAS-i.
- Kululae jaoks lisa Azure'is eelarveteavitused. Need ei peata teenust automaatselt.

## Arendus ja kontroll ilma Azure'ita

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r deploy/azure/requirements.txt
.venv/bin/python recorder/tests/test_core.py
.venv/bin/python recorder/tests/test_azure.py
az bicep build --file deploy/azure/main.bicep --stdout > /dev/null
docker build -f deploy/azure/Dockerfile -t raadio-azure-test .
```

Windowsis kasuta `.venv\Scripts\python.exe`. Ainult lähtekoodipaketi loomiseks:

```sh
python3 deploy/azure/deploy.py --package-only /tmp/raadio-functions.zip
```

Testid ei vaja Azure'i kontot ega raadiovoogu. CI kontrollib teste, Bicep-malli
ja konteineri ehitamist, kuid ei loo pilveressursse ega avalda tõmmist.

## Eemaldamine

Azure Portalis vali **ainult demo jaoks loodud ressursigrupp**, kontrolli selle
sisu ja kustuta see. See eemaldab ka salvestused. Ära kustuta olemasolevaid
ühiseid ressursigruppe. Registrisse avaldatud tõmmis eemaldatakse eraldi.
