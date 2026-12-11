# GPU Monitor — Design (2026-12-10)

App Windows per monitorare GPU, VRAM e processi che la impegnano. Scelta: **Python + Tkinter** (approvato dall'utente).

## Contesto macchina
- AMD Radeon Graphics (iGPU) + NVIDIA GeForce RTX 5070 Ti (dGPU)
- Python 3.11, psutil 5.9.8 già installati; .NET 10, Node 22 disponibili
- Contatori PDH verificati: `GPU Process Memory`, `GPU Adapter Memory`, `GPU Engine` (istanze `pid_<pid>_luid_0x..._0x..._phys_N[_eng_N_engtype_T]`)

## Fonti dati
1. **NVML** (`nvidia-ml-py`, pip): utilizzazione %, VRAM usata/totale, temperatura, potenza, processi per-PID (compute + graphics) per la NVIDIA.
2. **PDH via ctypes** (`pdh.dll`, API piatta, zero dipendenze):
   - `GPU Adapter Memory` → totali dedicati/shared per adapter (LUID);
   - `GPU Process Memory` → VRAM **per processo** su tutti gli adapter. Contatore usato: `Local Usage` (su questa macchina `Dedicated Usage` riporta valori impossibili; la somma di `Local Usage` resta sotto la VRAM fisica);
   - `GPU Engine` → utilizzazione per processo: solo i path che terminano con `\Utilization Percentage` (il contatore `Running Time` della stessa object va escluso).
3. **psutil** → PID → nome processo (cache TTL 5 s).
4. **Naming adapter LUID→nome**: NVIDIA via fingerprint dell'overlap PID con NVML; AMD via `DriverDesc` dal registro; adapter non nominati con memoria trascurabile (< `MINIMAL_ADAPTER_BYTES`) vengono nascosti.

## Architettura
- `gpu_monitor.py` in un singolo file: PDH wrapper ctypes, discovery istanze via `typeperf -qx` (refresh istanze 20 s, re-controllo adapter 60 s, diff handle), Sampler thread (1 s) → `queue.Queue` → UI thread Tkinter (`after`).
- Storico: `deque` per adapter (maxlen 7200 = 2 h a 1 s); grafici(Canvas) finestra configurabile 1m/5m/10m/30m/1h/tutto.
- UI: card per GPU (nome, % util con grafico ad area, barra VRAM, temp/potenza NVIDIA), Treeview processi (Processo | GPU | VRAM dedicata | VRAM shared | Util % | PID) ordinabile, filtro inattivi (<1 MB e <0.5%), barra di stato.
- Tema scuro custom (ttk clam + Canvas).
- **Terminazione processo** (aggiunta 2026-12-11): tasto destro sulla tabella o `Canc` → dialog di conferma → `psutil` terminate (fallback kill dopo 3 s); esito in barra di stato; AccessDenied/NoSuchProcess gestiti.
- **Tray icon** (aggiunta 2026-12-11, `pystray` + `Pillow`): icona 64×64 con i GB di VRAM *libera* della GPU principale (la più VRAM) colorati per utilizzo + barra mini; tooltip con libera/totale per ogni adapter; menu «Mostra GPU Monitor» (default, doppio click) / info VRAM / «Uscita». `X` minimizza nel tray (balloon la prima volta), uscita solo dal menu. Aggiornamento icona ogni 5 s solo se il valore cambiato; azioni pystray marshalizzate alla thread Tk via coda.

## Modalità CLI
- default: GUI; `--selftest`: 3 campioni + JSON in stdout (verifica data layer, no GUI); `--smoke N`: GUI per N secondi, exit code != 0 se eccezioni UI o aggiornamenti mancanti.

## Error handling
- NVML assente → solo PDH, nessuna features NVIDIA extra, niente crash.
- pystray/Pillow assenti → tray disattivata, `X` chiude direttamente, messaggio in barra di stato.
- typeperf fallimento/vuoto → snapshot vuoto + messaggio in status bar.
- Contatori PDH su istanze morte → status errore per-contatore, skip.
- Adapter senza nome → etichetta "GPU N (luid 0x...)" o nascosto se inattivo.

## Test
- `--selftest` (confronto valori con nvidia-smi), `--smoke 8` (GUI loop), avvio manuale.