# TSC: Throughput-Safe Coordination of Prefetch Throttling and Shared-LLC Partitioning

Hardware prefetchers and last-level cache (LLC) partitioning compete for the same cache space and DRAM bandwidth, yet usually act independently. **TSC** coordinates them, and keeps a throttling step only if measured IPC shows it stays within a small loss budget.

Built on ChampSim (Pythia release), evaluated with the IPCP and Pythia prefetchers and Utility-based Cache Partitioning (UCP).

## How it works
- **Trial and keep:** each throttle step is tentative, and is kept only if throughput loss is at most 0.5% and the throttled core loses at most 1%.
- **Accuracy hold:** prefetchers with accuracy below 0.15 are held down and re-checked periodically.
- **Better partitioning:** UCP's utility is weighted by each core's prefetch success rate.
- **Low cost:** about 84 bytes of state per core, with IPCP and Pythia unmodified.

## Results
Throughput change over independent prefetching + UCP, at 2.4 GB/s of DRAM bandwidth per core:

| Setup | IPCP | Pythia |
|---|---|---|
| 4 cores, 22 mixes | +7.1% | 0.0% |
| 8 cores, 19 of 20 mixes | +6.0% | +0.1% |

With ample bandwidth (9.6 GB/s per core) the change is small: +0.6% (IPCP) and -0.2% (Pythia). Full method, ablation and limitations are in [`latex_report/`](latex_report/).

## Repository guide
| Path | Contents |
|---|---|
| `src/coord.cc` | The coordinator |
| `replacement/ucp.llc_repl` | UCP partitioning |
| `scripts/oracle_search.py` | Static oracle study |
| `scripts/eval_coord.py` | Coordinator evaluation |
| `latex_report/` | Report source, result data and figures |

## Running
The Pythia build needs [libbf](https://github.com/mavam/libbf), and the experiments need DPC-3 SPEC CPU traces.
```bash
git clone https://github.com/mavam/libbf.git libbf
cmake -S libbf -B libbf/build
cmake --build libbf/build -j
./build_official_pythia.sh 4
python3 scripts/eval_coord.py --dry-run   # lists the planned evaluation runs
```

## Team
Madhur Vaidya, Anandu Gagarin and Shanmugavignesh, IIT Hyderabad.

## Credits
Based on [ChampSim](https://github.com/ChampSim/ChampSim) and [Pythia](https://github.com/CMU-SAFARI/Pythia). See `LICENSE` and `LICENSE.champsim`.
