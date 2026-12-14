# Radoff 1.0.1

## Italiano

Prima release dal repository pubblico `radoff-life/Radoff-OfficialHA`, da
cui il Marketplace di Home Assistant installa l'integrazione come *Radoff
Official*. Le funzioni sono quelle della 1.0.0, descritte qui sotto: per chi
usa l'integrazione cambiano solo i riferimenti al repository, cioè i link
alla documentazione e alle segnalazioni e lo User-Agent delle chiamate a
Radoff. Richiede Home Assistant 2026.11.0 o successivo.

## English

First release from the public repository `radoff-life/Radoff-OfficialHA`,
from which the Home Assistant Marketplace installs the integration as
*Radoff Official*. The features are those of 1.0.0, described below: for
those who use the integration, only the references to the repository change,
that is the documentation and issue tracker links and the User-Agent of the
calls to Radoff. Requires Home Assistant 2026.11.0 or later.

# Radoff 1.0.0

## Italiano

Prima release dell'integrazione mantenuta da Radoff. Richiede Home Assistant
2026.11.0 o successivo.

### Se arrivi dall'integrazione originale

- **Cambia il repository**: da `raelix/HA-Radoff-integration` a
  `radoff-life/Radoff-OfficialHA`. Il dominio `radoff` è lo stesso,
  quindi configurazione ed entità migrano da sole al primo avvio, con gli
  stessi entity ID e lo stesso storico (per chi è passato dalla 2.0.0, vedi
  «Dalla 2.0.x»).
- **Non eliminare l'integrazione e non scegliere «Elimina e disinstalla» per
  l'originale nel Marketplace**: cancellano la configurazione insieme a
  device ed entità. Sostituisci solo il codice. Se l'originale viene dal
  Marketplace, il Marketplace non installa *Radoff Official* al suo posto:
  cancella a mano la cartella `custom_components/radoff`, riavvia, installa
  *Radoff Official* dal Marketplace e riavvia. Se l'avevi installata a mano,
  puoi anche sostituire i file con lo zip di questa release e riavviare
  (README, «Switching from the original integration»).
- Dopo l'aggiornamento una riparazione ti chiede di scegliere il dominio, una
  volta sola: fino ad allora l'integrazione non si carica. Poi un'altra
  riparazione propone di passare dalla password a una chiave di accesso.

### Cosa cambia

- **Solo Now+ e Sense.** Now, Sismoff, City e Life non sono supportati,
  nemmeno in best effort. I device già presenti di un tipo non supportato,
  come il Now, restano con lo storico, non ricevono più dati e sono elencati
  in una riparazione; si eliminano a mano.
- **Temperatura più alta di circa 4 °C** se arrivi dalla 1.0.0 o precedenti:
  il fattore 0.00835 era sbagliato ed è stato tolto. Dalla 2.0.x non cambia
  niente.
- **TVOC** con l'unità dichiarata dall'API, `V - Ix`, al posto di µg/m³: le
  statistiche a lungo termine di quell'entità si interrompono e ripartono.
- **Livelli di qualità rinominati**: `medium` sparisce, e gli stati sono
  quelli dell'API, mostrati con le parole dell'app Radoff. Controlla le
  automazioni che confrontano un sensore `*_index` con uno stato.
- **Polling**: il predefinito passa da 60 a 300 secondi, con un minimo di 60,
  e ora si cambia da «Configura».
- **Dalla 2.0.x**:
  - un'entità di misura è non disponibile solo quando il suo device è
    disconnesso, non più dopo dieci minuti senza dati nuovi;
  - «Connessione cloud» e «Ultimi dati ricevuti» continuano con gli stessi
    entity ID e lo storico. «Ultimi dati ricevuti» tiene l'ultimo orario
    invece di passare a «sconosciuto» quando Radoff non ha dati del device;
  - se sei passato dalla 1.0.0 alla 2.0.0, le vecchie entità che ha
    lasciato non disponibili hanno gli entity ID originali e lo storico di
    prima: questa versione le lascia come sono.

### Novità

- **Radoff Sense**, con il radon.
- **Due entità diagnostiche per device**: «Connessione cloud» e «Ultimi dati
  ricevuti», l'ora dell'ultimo dato. Restano disponibili anche col device
  disconnesso.
- **Chiave di accesso**: la password serve una volta sola, per creare una
  chiave legata a questa installazione di Home Assistant, e non viene
  salvata. Rimuovere l'integrazione revoca la chiave, se Radoff è
  raggiungibile in quel momento. Un account ha al massimo cinque chiavi.
- **Diagnostica** scaricabile, senza credenziali né dati personali.

### Limiti noti

- Un account con l'autenticazione a più fattori non si può aggiungere.
- Con la chiave di accesso i sensori di un device sono ordinati per nome
  interno della misura, non come nell'app Radoff.
- Funziona solo via cloud: servono internet per Home Assistant e per il
  device.

## English

First release of the integration maintained by Radoff. Requires Home
Assistant 2026.11.0 or later.

### If you come from the original integration

- **The repository changes**: from `raelix/HA-Radoff-integration` to
  `radoff-life/Radoff-OfficialHA`. The `radoff` domain is the same, so
  your configuration and entities are migrated on the first start, with the
  same entity IDs and the same history (if you went through 2.0.0, see "From
  2.0.x").
- **Do not delete the integration, and do not choose "Delete and uninstall"
  for the original in the Marketplace**: both delete its setup together with
  its devices and entities. Replace only the code. If the original comes
  from the Marketplace, the Marketplace does not install *Radoff Official*
  over it: delete the `custom_components/radoff` folder by hand, restart,
  install *Radoff Official* from the Marketplace and restart. If you
  installed it by hand, you can also replace the files with this release's
  zip and restart (README, "Switching from the original integration").
- After the update a repair asks you to pick your domain, once: until you
  do, the integration does not load. Another repair then offers to switch
  from your password to an access key.

### What changes

- **Now+ and Sense only.** Now, Sismoff, City and Life are not supported,
  not even on a best-effort basis. Devices of an unsupported type you
  already have, such as a Now, are kept with their history, stop receiving
  data and are listed in a repair; you delete them by hand.
- **Temperature about 4 °C higher** if you come from 1.0.0 or earlier: the
  0.00835 factor was wrong and is gone. Nothing changes from 2.0.x.
- **TVOC** in the unit the API declares, `V - Ix`, instead of µg/m³: that
  entity's long-term statistics break and start again.
- **Quality levels renamed**: `medium` is gone, and the states are the API's,
  shown with the Radoff app's words. Check automations that compare an
  `*_index` sensor with a state.
- **Polling**: the default goes from 60 to 300 seconds, with a 60-second
  minimum, and can now be changed under "Configure".
- **From 2.0.x**:
  - a measure entity is unavailable only while its device is disconnected,
    no longer after ten minutes without fresh data;
  - *Cloud connection* and *Last data received* carry on under the same
    entity IDs, with their history. *Last data received* keeps its last time
    instead of going `unknown` when Radoff has no data for the device;
  - if you went from 1.0.0 through 2.0.0, the old entities it left
    unavailable hold the original entity IDs and the earlier history: this
    version leaves them as they are.

### What's new

- **Radoff Sense**, with radon.
- **Two diagnostic entities per device**: *Cloud connection* and *Last data
  received*, the time of the latest reading. Both stay available while the
  device is disconnected.
- **Access key**: your password is used once, to create a key tied to this
  Home Assistant installation, and is not stored. Removing the integration
  revokes the key, if Radoff can be reached at that moment. An account holds
  at most five keys.
- **Diagnostics** to download, without credentials or personal data.

### Known limitations

- An account with multi-factor authentication cannot be added.
- With an access key, a device's sensors are ordered by internal
  measurement name, not as the Radoff app orders them.
- Cloud only: Home Assistant and the device both need internet access.
