# GPU Monitor

Monitor delle GPU per Windows: metriche GPU/VRAM in tempo reale, elenco processi con consumo di VRAM per processo, terminazione diretta dei processi e icona di sistema nel tray con la VRAM libera.

![Screenshot GPU Monitor](docs/screenshot.png)

## Funzionalità

- **Metriche GPU in tempo reale**: utilizzo (%), clock, temperatura, potenza, memoria condivisa/dedicata — via NVML (NVIDIA) con fallback PDH (contatori Windows, incluso GPU integrate AMD).
- **VRAM per processo**: consumo di memoria video dedicato di ciascun processo (contatore PDH "Local Usage").
- **Tabella processi**: PID, nome, utilizzo GPU, VRAM per processo, ordinabile per colonna.
- **Termina processo**: tasto destro sulla riga (o tasto `Canc`) → conferma → `terminate()` con fallback `kill()`.
- **Icona tray**: mostra i GB di VRAM libera come numero grande, colorato in base all'uso (verde < 60%, giallo < 85%, rosso ≥ 85%); tooltip con il dettaglio per GPU; menu con "Mostra" e "Uscita".
- **Minimizza nel tray**: chiudendo la finestra con la X, l'app resta nel tray (notifica balloon al primo passaggio).

## Requisiti

- Windows 10/11
- Python 3.9+
- Dipendenze (vedi `requirements.txt`):
  - `nvidia-ml-py` — NVML per le metriche NVIDIA
  - `psutil` — nomi dei processi
  - `pystray` + `pillow` — icona di sistema (opzionali: senza pystray l'app funziona comunque, senza tray)

## Installazione

```bat
git clone https://github.com/CarloMaker/gpu-monitor.git
cd gpu-monitor
pip install -r requirements.txt
```

## Uso

```bat
python gpu_monitor.py
```

Opzioni da riga di comando:

| Opzione | Descrizione |
|---|---|
| `--selftest` | Test interno dei moduli di rilevamento e uscita |
| `--smoke N` | Esegue N cicli di campionamento senza aprire la GUI (test rapido) |

## Note tecniche

- I contatori PDH "Dedicated Usage" per processo su alcune macchine riportano valori incoerenti: il tool usa "Local Usage", la cui somma per processo resta entro la VRAM fisica.
- Il contatore GPU Engine espone due metriche per instance (`Utilization Percentage` e `Running Time`): i path vengono filtrati su `\Utilization Percentage`.
- NVML `usedGpuMemory` per processo può restituire `None` su alcune configurazioni: in quel caso si usa il fallback PDH.

## Struttura

```
gpu_monitor.py   — applicazione (GUI tkinter + sampler + tray)
requirements.txt — dipendenze
docs/plans/      — documento di design
```

## Licenza

Nessuna licenza specificata.
