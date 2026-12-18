# TelcoNet Sentinel

> OSPF 경로 설계부터 BFD 장애 탐지, N-1·SRLG 감사, 실시간 텔레메트리까지 하나의 재현 가능한 랩으로 연결한 Network Resilience & Telemetry Lab

[![validate](https://github.com/teriyakki-jin/telconet-sentinel/actions/workflows/validate.yml/badge.svg)](https://github.com/teriyakki-jin/telconet-sentinel/actions/workflows/validate.yml)
[![containerlab E2E](https://github.com/teriyakki-jin/telconet-sentinel/actions/workflows/lab-e2e.yml/badge.svg)](https://github.com/teriyakki-jin/telconet-sentinel/actions/workflows/lab-e2e.yml)
[![CodeQL](https://github.com/teriyakki-jin/telconet-sentinel/actions/workflows/codeql.yml/badge.svg)](https://github.com/teriyakki-jin/telconet-sentinel/actions/workflows/codeql.yml)
[![OpenSSF Scorecard](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fapi.scorecard.dev%2Fprojects%2Fgithub.com%2Fteriyakki-jin%2Ftelconet-sentinel&query=%24.score&label=OpenSSF%20Scorecard&cacheSeconds=300)](https://scorecard.dev/viewer/?uri=github.com/teriyakki-jin/telconet-sentinel)

이 프로젝트는 OSPF와 BFD 명령어를 따라 해본 기록이 아니다. Access–Aggregation–Core 망을 직접 설계하고, 장애 탐지부터 우회 경로 수렴과 서비스 복구까지 실제 FRR 환경에서 확인한 개인 프로젝트다.

FRRouting 라우터 6대를 containerlab으로 구성하고, 링크 carrier는 살아 있지만 패킷만 사라지는 원격 블랙홀을 주입했다. OSPF 단독 구성과 BFD 연동 구성을 반복 비교한 뒤 링크·노드 N-1과 SRLG 분석으로 범위를 넓혔다. 별도의 호스트 수집기는 여섯 라우터의 인터페이스·OSPF·BFD·서비스 경로를 1초 주기로 읽어 현재 상태를 보여준다. 실험 결과는 원시 로그에서 다시 계산하고, 운영 상태는 Prometheus와 Grafana에서 확인한다.

> 이 저장소는 개인 학습용 로컬 시뮬레이션이다. 실제 통신사 망 정보나 운영 데이터는 사용하지 않았으며, 모든 수치는 이 랩의 토폴로지·설정·측정 방식에서 얻은 관측값이다.

## 한눈에 보기

| 구분 | 구현한 내용 |
|---|---|
| 네트워크 | FRR 6대, Single Area 0, `/31` transit, 명시적 primary/backup cost |
| 장애 실험 | carrier-up 원격 블랙홀 주입, OSPF-only/BFD 프로필 자동 반복 |
| 실험 preflight | OSPF neighbor·RIB/FIB·BFD timer를 intent와 비교하고 drift 시 장애 주입 차단 |
| 측정 | BFD·OSPF·RIB·ICMP 완료 조건, monotonic/epoch timestamp 원시 로그 |
| 복원력 감사 | 링크 11개·전송 노드 4개 N-1 모델링, 실제 FRR 15개 장애·120개 조건 대조, 선언형 SRLG 분석 |
| 운영 가시성 | 6-router typed telemetry, bounded SQLite, Prometheus metrics·alert rule, Grafana dashboard |
| 재현성 | 42개 원시 로그 재계산, 64개 artifact manifest, 설정 fingerprint, CI E2E provenance attestation |

처음 보는 경우에는 [핵심 결과](#핵심-결과) → [OSPF 망 설계](#ospf-망-설계) → [실험 방법](#실험-방법) 순서로 읽으면 된다. 결과에 대한 기술적 해석은 [분석 결과 보고서](docs/ANALYSIS_REPORT.md), 수치의 출처와 무결성은 [자동 생성 실험 보고서](docs/EXPERIMENT_REPORT.md)에서 확인할 수 있다.

![OSPF 경로 설계, BFD 탐지, N-1 감사와 장애 복구 타임라인을 묶은 Network Operations Overview](docs/assets/grafana-network-overview.png)

이 화면은 OSPF 경로 정책, OSPF-only/BFD 반복 실험, 링크·노드 N-1, SRLG와 최신 수렴 run을 한곳에 모은 요약 화면이다. 대시보드는 로컬에서 마지막으로 실행한 run을 표시하므로, 캡처의 `1,142ms`와 아래 CI run의 `1,080ms`는 서로 다른 실행에서 얻은 관측 상한이다. 여러 단계에 같은 시간이 표시되면 한 번의 100ms polling 표본에서 함께 처음 관측됐다는 뜻이며, 카드 순서는 실제 이벤트 사이의 시차가 아니라 수집기의 단계별 완료 계약을 나타낸다.

## 무엇을 확인했나

이 프로젝트는 한 가지 질문에서 시작했다.

> 라우팅 경로를 의도대로 설계해도, 장애를 늦게 탐지하거나 예비 경로가 같은 위험을 공유하면 서비스 복구를 보장할 수 있는가?

이를 다음 순서로 확인했다.

| 단계 | 확인한 내용 | 결과 |
|---|---|---|
| 1. 런타임 정합성 | 실제 FRR 상태가 설계와 일치하는가 | 13개 preflight 조건 통과 시에만 장애 주입 |
| 2. OSPF 경로 설계 | cost로 정상 경로와 우회 경로를 고정할 수 있는가 | 정상 cost `30`, 우회 cost `140` |
| 3. 장애 탐지 | carrier-up 블랙홀에서 OSPF와 BFD의 탐지 차이는 얼마인가 | BFD p95 탐지 상한 `519ms`, OSPF `4,058ms` |
| 4. 수렴 과정 | 장애부터 data plane 복구까지 어떤 완료 조건을 확인해야 하는가 | BFD·OSPF·RIB·ICMP 조건을 단계별로 검증 |
| 5. 설계 복원력 | 모든 단일 링크·전송 노드 장애를 우회할 수 있는가 | 모델 15개 시나리오와 FRR 런타임 120개 조건 모두 통과 |
| 6. 공유 위험 | N-1을 통과한 설계도 복합 장애에서 안전한가 | `service-entry` SRLG에서 outage 확인 |
| 7. 운영 가시성 | 지금 어떤 링크·인접 관계·경로가 선택됐는가 | 6대 FRR의 상태를 typed snapshot으로 수집해 topology·traffic·drop·route dashboard에 표시 |

즉, 이 프로젝트의 핵심은 “BFD가 빠르다”에서 끝나지 않는다. 빠른 탐지, 올바른 경로 설계, 실제 도달성, 공유 위험을 같은 실험 체계 안에서 연결했다.

## 핵심 결과

### OSPF-only와 BFD 반복 비교

OSPF-only와 BFD 구성을 각각 20회 실행했다. 매 회차마다 정상 metric `30`을 확인한 뒤 동일한 인터페이스에 블랙홀을 주입했다.

| 탐지 결과 | OSPF only | BFD 100ms × 3 | 개선 |
|---|---:|---:|---:|
| p50 상한 | 3,794.5ms | 498ms | 86.88% 단축 |
| p95 상한 | 4,058ms | 519ms | 87.21% 단축 |
| 최대 상한 | 4,158ms | 523ms | 87.42% 단축 |
| 전환 전 손실 p95 | 37 packets | 3 packets | 34 packets 감소 |
| 표본 | 20회 | 20회 | 총 40회 |

![OSPF와 BFD 20회 반복 실험 Grafana 대시보드](docs/assets/grafana-bfd-repeated-trials.png)

### 수렴 타임라인

한 번의 장애에서는 control plane과 data plane의 상태 변화를 100ms 간격으로 수집했다.

```text
blackhole_injected
  → bfd_down
  → ospf_neighbor_down
  → route_failover (metric 30 → 140)
  → data_plane_recovered
```

[main containerlab E2E run](https://github.com/teriyakki-jin/telconet-sentinel/actions/runs/34012546439)에서 확인한 관측 상한은 다음과 같다.

| 결과 | 관측 상한 |
|---|---:|
| 장애 주입 → BFD·OSPF Down 및 backup metric `140` 확인 | 799ms |
| 장애 주입 → 최초 ICMP 응답 확인 | 1,080ms |

이 값은 프로토콜 내부 처리시간이나 실서비스 SLA가 아니다. FRR 10.7.0, BFD 100ms × 3, 해당 OSPF 설정과 100ms polling 조건에서 수집기가 상태를 확인한 시점의 상한이다. Prometheus의 1초 scrape 표본으로 sub-second 수렴 시간을 계산하지 않았다.

### N-1과 공유위험 분석

초기 설계에서는 `core1--service-host`가 단일 장애점이었다. `core2--service-host`를 추가한 후보 설계를 만들고 같은 감사 엔진으로 다시 계산했다.

| 검증 | 초기 설계 | 서비스 이중화 후보 |
|---|---:|---:|
| 단일 링크 | 10개 중 `OUTAGE` 1개 | 11개 모두 서비스 경로 유지 |
| 전송 노드 | `core1` 제거 시 서비스 단절 | `agg1`, `agg2`, `core1`, `core2` 각각 제거해도 경로 유지 |
| 모델–런타임 대조 | 미수행 | 15개 장애, 120개 route·ICMP 조건 통과 |
| 선언된 SRLG | 미검증 | `service-entry` 동시 단절에서 `OUTAGE` |

N-1 통과는 물리적으로 독립된 두 경로를 증명하지 않는다. 그래서 `failure-domains.yml`에 함께 소실될 링크와 노드를 선언하고 복합 장애로 다시 계산했다.

그래프 계산만으로 PASS를 선언하지 않았다. Intent에서 11개 링크 장애와 4개 전송 노드 장애를 typed plan으로 만들고, 실제 FRR 인터페이스를 하나씩 격리했다. 각 시나리오에서 access1·access2의 장애 후 route metric과 ICMP, 복구 후 route metric과 ICMP를 비교해 총 120개 조건을 확인했다. 다음 장애를 넣기 전에는 7개 FRR 노드의 OSPF adjacency가 모두 `Full`로 돌아왔는지도 검사한다. [검증 CI run](https://github.com/teriyakki-jin/telconet-sentinel/actions/runs/38834563515)은 15개 시나리오와 120개 조건을 모두 통과했고, main에서 생성한 archive에는 GitHub Actions provenance attestation을 발급했다.

이 과정에서 모델의 순방향 metric은 맞지만 service-host의 역방향 두 경로가 cost `41/41`로 겹치는 ECMP를 실제로 발견했다. backup 인터페이스 cost를 조정해 `41/50`으로 분리한 뒤 전체 행렬을 다시 통과시켰다. 단순히 테스트 수를 늘린 것이 아니라, 런타임 검증으로 설계 결함 하나를 찾아 수정한 사례다.

대시보드의 `15/15`, `120/120`은 Prometheus scrape로 실험을 다시 계산한 값이 아니다. 위 attested run의 commit·workflow run·archive SHA-256을 담은 [게시용 요약](evidence/runtime-n1-dashboard.json)을 API가 읽어 metrics로 노출한다. 시작할 때 현재 candidate intent·containerlab·실제 mount되는 FRR 설정의 fingerprint와 정확한 15개 장애 목록이 요약과 다르면 API가 fail closed한다. 요약 파일이 누락돼도 결과를 숨긴 채 기동하지 않고 시작을 중단한다. 원본 route·neighbor·ping 관측과 expected/actual 비교는 CI evidence archive가 기준이다.

| Failure Domain | 장애 범위 | 결과 |
|---|---|---|
| `primary-site-power` | `agg1`, `core1` 동시 손실 | `DEGRADED`, access1 cost `30 → 140` |
| `service-entry` | 두 service-facing 링크 동시 단절 | `OUTAGE`, 두 Access 모두 unreachable |

![초기 설계 GAP, 서비스 이중화 후보와 15개 런타임 장애 검증 결과를 비교한 Grafana 대시보드](docs/assets/grafana-n1-resilience.png)

## OSPF 망 설계

모든 라우터는 Area 0에 두었다. 자동 cost 대신 primary `10`, backup `100`, inter-core `20`을 직접 지정해 실험마다 같은 경로가 선택되도록 했다.

```text
================================================================================
                         OSPF Area 0 Network Architecture
================================================================================

             [ Service Network · 10.20.0.0/24 · Passive ]
                                   │
                                   ▼
         ┌──────────────────┐   Cost 20   ┌──────────────────┐
         │  core1 · .0.31   ├─────────────┤  core2 · .0.32   │
         └─────┬────────┬───┘             └───┬────────┬─────┘
    Primary 10 │        ╲ Backup 100  Backup 100 ╱        │ Primary 10
               ▼         ╲                   ╱         ▼
         ┌──────────────────┐             ┌──────────────────┐
         │  agg1 · .0.21    │             │  agg2 · .0.22    │
         └─────┬────────┬───┘             └───┬────────┬─────┘
    Primary 10 │        ╲ Backup 100  Backup 100 ╱        │ Primary 10
               ▼         ╲                   ╱         ▼
         ┌──────────────────┐             ┌──────────────────┐
         │ access1 · .0.11  │             │ access2 · .0.12  │
         └──────────────────┘             └──────────────────┘

Router-ID: 10.255.0.x/32 · Transit: /31 point-to-point
```

access1 기준 경로는 다음과 같다.

```text
정상 경로  : access1 → agg1 → core1 → service
OSPF cost  : 10 + 10 + 10 = 30

장애 우회  : access1 → agg2 → core2 → core1 → service
OSPF cost  : 100 + 10 + 20 + 10 = 140
```

| 설계 선택 | 이유 |
|---|---|
| Single Area 0 | multi-area 변수를 제외하고 장애 탐지와 수렴에 집중 |
| `/31` point-to-point | transit 주소 절약, DR/BDR 선출이 필요 없는 링크로 명시 |
| Loopback `/32` router-id | 물리 인터페이스와 분리된 라우터 식별자 사용 |
| Passive customer/service interface | prefix는 광고하되 단말과 adjacency를 맺지 않음 |
| Explicit cost 10/100/20 | primary/backup 정책을 결정론적으로 검증 |
| BFD는 탐지에만 사용 | OSPF 경로 정책을 유지한 채 탐지 시간만 비교 |

주소 계획과 인터페이스별 설정은 [OSPF 설계 문서](docs/OSPF_DESIGN.md)에 정리했다.

## 실험 방법

### 블랙홀 장애

`agg1:eth1`의 carrier는 유지하고 ingress 패킷만 100% 차단한다. 물리 링크 Down 이벤트에 의존하지 않고 hello/dead timer와 BFD의 차이를 확인하기 위한 조건이다.

| 항목 | 설정 |
|---|---|
| OSPF only | hello 1초, dead 4초 |
| BFD | minimum TX/RX 100ms, multiplier 3 |
| Probe | 100ms 간격 ICMP 80개, `ping -D` epoch timestamp |
| 수렴 조건 | 서비스 경로 metric `140`, traceroute 우회 경로 관측 |
| 반복 횟수 | 프로필별 20회 |
| 통계 | median p50, nearest-rank p95, maximum |

### Evidence 재계산

README의 숫자를 대시보드에서 수기로 옮기지 않았다. 원시 로그를 다시 파싱해 JSON evidence를 만들고, 테스트에서 같은 값을 재계산한다.

```text
단회 2개 + 반복 40개 원시 로그
  → timestamp·ping sequence·TTL·route metric 파싱
  → p50·p95·max 계산
  → topology·FRR 설정 SHA-256 검증
  → evidence/bfd-repeated-trials.json
  → docs/EXPERIMENT_REPORT.md
  → evidence/manifest.json (64개 입력·결과 bundle digest)
  → FastAPI /metrics
  → Prometheus · Grafana

candidate intent + containerlab topology
  → typed N-1 runtime plan (11 links + 4 transport nodes)
  → FRR fault injection · route/ICMP observation
  → 15 scenarios · 120 expected/actual checks
  → signed live E2E evidence archive
  → evidence/runtime-n1-dashboard.json (attested run provenance index)
  → FastAPI /metrics → Prometheus · Grafana
```

- [40개 원시 로그](evidence/repeated)
- [반복 실험 JSON](evidence/bfd-repeated-trials.json)
- [자동 생성된 실험 보고서](docs/EXPERIMENT_REPORT.md)
- [검증 가능한 evidence manifest](evidence/manifest.json)
- [실험 자동화 스크립트](scenarios/bfd_repeated_trials_lab.sh)
- [집계 구현](src/telconet_sentinel/repeated_trials.py)
- [보고서 생성기](src/telconet_sentinel/report.py)

보고서는 단회 비교, 반복 실험, SRLG 감사 evidence의 SHA-256과 configuration fingerprint를 함께 기록한다. 생성 시 단회·반복 결과는 42개 원시 로그에서 다시 계산하고, fingerprint는 현재 랩 설정과 대조하며, SRLG 결과는 versioned intent와 failure-domain 선언에서 다시 계산한다. 어느 한 단계라도 맞지 않으면 생성을 중단하고, 입력 evidence가 바뀌었는데 보고서를 다시 만들지 않아도 integration test가 실패한다.

저장소를 clone한 사람은 다음 한 줄로 같은 검증을 수행할 수 있다. 이 명령은 랩 설정 17개, 원시 측정 42개, 파생 evidence 4개와 생성 보고서 1개를 다시 확인한다. 파일 해시만 비교하는 것이 아니라 원시 로그에서 통계를 재계산하고 현재 intent에서 SRLG 결과와 보고서를 다시 만든 뒤 manifest의 bundle digest와 대조한다. 게시용 runtime N-1 요약은 attested archive를 대신하지 않으며, 검증된 run과 원본 evidence를 찾기 위한 provenance index로 취급한다.

```bash
uv run telconet-evidence verify --project-root .
telconet-report --output docs/EXPERIMENT_REPORT.md
```

main·정기 실행에서 만들어지는 live E2E evidence archive에는 GitHub Actions OIDC와 Sigstore 기반 provenance attestation을 발급한다. 따라서 다운로드한 archive가 이 저장소의 어떤 commit과 workflow에서 생성됐는지 별도로 검증할 수 있다. 자세한 절차와 신뢰 경계는 [Evidence 검증 가이드](docs/EVIDENCE_VERIFICATION.md)에 정리했다.

## 프로젝트 구조

네트워크 실험과 분석 코드는 다음 흐름으로 연결된다.

```mermaid
flowchart LR
    INTENT["versioned intent YAML"] --> LAB["containerlab · FRR"]
    INTENT --> AUDIT["link · node · SRLG audit"]
    AUDIT --> PLAN["typed runtime N-1 plan"]
    INTENT --> PREFLIGHT["intent-runtime conformance"]
    LAB --> SNAPSHOT["OSPF · RIB/FIB · BFD snapshot"]
    SNAPSHOT --> PREFLIGHT
    PREFLIGHT -->|PASS| FAULT["carrier-up blackhole"]
    PLAN --> MATRIX["15-scenario FRR fault matrix"]
    LAB --> MATRIX
    MATRIX --> RAW
    FAULT --> OBSERVE["BFD · OSPF · RIB · ICMP"]
    OBSERVE --> RAW["timestamped raw logs"]
    LAB --> TELEMETRY["host telemetry collector · 1s"]
    TELEMETRY --> SNAPSHOTS["validated typed snapshots"]
    RAW --> EVIDENCE["recalculated evidence"]
    EVIDENCE --> REPORT["traceable experiment report"]
    EVIDENCE --> API["FastAPI · SQLite · /metrics"]
    SNAPSHOTS --> API
    AUDIT --> REPORT
    AUDIT --> API
    API --> PROM["Prometheus"]
    PROM --> GRAFANA["Grafana"]
```

| 계층 | 역할 |
|---|---|
| `intent.py` | versioned YAML 검증과 `Topology` 생성 |
| `fault.py` | 링크·노드·복합 장애를 공통 `FaultScenario`로 표현 |
| `audit.py` | 정상 경로와 장애 후 경로를 비교해 `FaultAuditResult` 생성 |
| `failure_domain.py` | 선언된 SRLG 검증과 복합 장애 계산 |
| `resilience.py` | 링크·노드 N-1 결과를 API와 Prometheus 형식으로 변환 |
| convergence collector | FRR JSON과 ICMP를 monotonic clock으로 수집 |
| `runtime_conformance.py` | 장애 전 FRR snapshot을 intent·실험 profile과 비교하고 실행 여부 판정 |
| `runtime_resilience.py` | intent의 N-1 결과를 실제 인터페이스 장애 plan으로 변환하고 120개 관측 조건 대조 |
| `telemetry_collector.py` | 고정된 6대 FRR에서 인터페이스·OSPF·BFD·서비스 경로를 allowlist 명령으로 수집 |
| `telemetry_config.py` | 수집 대상과 intent·containerlab을 결합하고 topology fingerprint·허용 인터페이스 검증 |
| `telemetry_store.py` | 검증된 최근 telemetry snapshot 120개를 메모리 또는 SQLite에 제한 보관 |
| `telemetry_metrics.py` | 현재 snapshot을 bounded-label Prometheus metrics로 변환 |
| `report.py` | 측정 evidence와 모델 감사를 검증해 재생성 가능한 Markdown 보고서 작성 |

링크·노드·SRLG 분석은 같은 경로 계산 코드를 사용한다. API는 Docker socket이나 container 명령에 접근하지 않고, 호스트 수집기가 전송한 typed event와 telemetry snapshot, 계산된 결과만 저장한다. 자세한 경계는 [시스템 아키텍처 문서](docs/ARCHITECTURE.md)와 [운영 텔레메트리 문서](docs/TELEMETRY.md)에서 설명한다.

## 실행

### 대시보드와 API

```bash
docker compose up -d --build
```

| 서비스 | URL |
|---|---|
| Network overview | `http://127.0.0.1:3000/d/telconet-network-overview` |
| BFD 반복 비교 | `http://127.0.0.1:3000/d/telconet-bfd-repeated-trials` |
| Live convergence | `http://127.0.0.1:3000/d/telconet-live-convergence` |
| Live network telemetry | `http://127.0.0.1:3000/d/telconet-live-telemetry` |
| N-1 resilience | `http://127.0.0.1:3000/d/telconet-n1-resilience` |
| Shared-risk resilience | `http://127.0.0.1:3000/d/telconet-srlg-resilience` |
| Prometheus | `http://127.0.0.1:9090` |
| API docs | `http://127.0.0.1:18000/docs` |

모든 포트는 loopback에만 연다. Grafana dashboard와 datasource는 파일로 provisioning하고 anonymous read-only viewer로 실행한다.

### Live telemetry

대시보드 스택과 containerlab은 따로 실행한다. 먼저 위 `docker compose up -d --build` 명령으로 API·Prometheus·Grafana를 올린다.

Linux 또는 WSL2에서 baseline lab을 배포한다.

```bash
sudo containerlab deploy --topo lab/telconet.clab.yml
```

같은 호스트에서 수집기를 실행하면 1초 간격으로 계속 snapshot을 전송한다. 중지는 `Ctrl+C`다.

```bash
uv run telconet-telemetry --config lab/telemetry-targets.yml --api-url http://127.0.0.1:18000
```

한 번만 수집해 연결과 화면을 확인하려면 다음 스크립트를 실행한다.

```bash
bash scenarios/telemetry_demo.sh
```

수집이 시작되면 [Live Network Telemetry](http://127.0.0.1:3000/d/telconet-live-telemetry)에서 topology, selected route, OSPF·BFD 상태, 인터페이스 traffic·drop을 확인할 수 있다. 이 1초 telemetry는 현재 상태를 보기 위한 운영 관측이며, sub-second 수렴 근거는 아니다. 수렴 시간은 별도의 100ms collector가 남긴 원본 이벤트 timestamp로 계산한다.

![6대 FRR 토폴로지와 OSPF, BFD, 경로, 인터페이스 상태를 함께 보여주는 Live Network Telemetry](docs/assets/grafana-live-telemetry.png)

캡처 시점에는 라우터 랩이 연결되지 않아 topology inventory만 표시되고 OSPF·BFD·경로·인터페이스 값은 `UNKNOWN`이다. 수집 실패를 정상이나 장애로 단정하지 않는 화면 동작을 그대로 남겼다. 랩과 수집기가 연결되면 같은 패널에 실제 neighbor, selected route, interface state와 traffic이 채워진다.

```bash
docker compose down
```

### Neutron 포트가 ACTIVE인데 VM에서 서비스가 안 보인다면?

같은 OVS 브리지에 Nova VM과 Containerlab의 `client-a`를 연결했다. 두 단말이 같은 서비스를 바라보도록 하고, 장애 구간을 하나씩 바꿔 가며 응답이 어디에서 끊기는지 비교했다.

액세스 링크를 내리자 Neutron 포트는 `ACTIVE`, FRR의 OSPF cost는 `30`을 유지했지만 두 단말 모두 서비스에 도달하지 못했다. VM의 정적 경로만 지웠을 때도 포트 상태와 cost는 같았다. 이때는 VM에서 게이트웨이까지 통신이 됐고 `client-a`는 서비스에도 도달했다.

![전송망, 액세스 링크, Neutron 포트, VM 정적 경로 장애를 한 번씩 재현한 Grafana 측정 결과](docs/assets/grafana-neutron-isolation.png)

단일 호스트 실험에서 네 가지 장애를 각각 한 번 주입하고 매번 원복을 확인했다. [OpenStack 연동 및 재현 절차](docs/NEUTRON_LAB.md) · [판정 코드](src/telconet_sentinel/neutron_isolation.py)

### ping이 되면 웹 서비스도 복구됐을까?

Nova VM에서 `10.20.0.10`으로 ping을 보내면서 매번 새 TCP 연결로 `/healthz`를 요청했다. 주 링크를 끊어 OSPF cost가 140으로 바뀐 뒤에도 HTTP 200과 예상 본문을 받았다. 반면 서비스 포트를 닫으면 ping만 성공했고, 서버가 503을 반환하도록 바꾸면 TCP 연결까지 성공했다.

원복할 때는 HTTP 200과 본문 `telconet-ready`를 모두 확인했다. 아래 값은 단일 랩에서 각 조건을 한 번씩 측정한 기록이다. VM에서 한 회차의 결과를 묶어 보내므로 최초 확인 시각이 같아도 계층별 복구 순서까지 판별할 수는 없다.

![Neutron VM의 ICMP, TCP, HTTP 장애별 응답과 원복 후 최초 성공 관측](docs/assets/grafana-neutron-service.png)

[실험 조건과 판정 기준](docs/NEUTRON_LAB.md#5-tcp-연결과-http-서비스-복구) · [VM 검사 스크립트](scenarios/neutron_service_guest.sh) · [실험 자동화](src/telconet_sentinel/neutron_service.py)

### VM의 접속 경로가 두 개라면?

같은 `access1:eth3` 링크를 통해 서비스에 접속하던 VM 두 대 중 한 대에만 `access2`로 이어지는 Neutron 포트를 추가했다. 링크를 끊었을 때 단일 NIC VM은 TCP 연결에 실패했다. 이중 NIC VM도 전환 도중 첫 요청은 시간 초과가 났지만, 다음 요청은 예비 경로에서 HTTP 200과 정상 본문을 받았다.

서버 로그에서도 요청 출발지가 `10.10.1.23 → 10.10.3.23 → 10.10.1.23`으로 바뀌었다. 이중 NIC VM의 두 포트를 모두 끄면 서비스에 도달하지 못했고, 예비 포트만 다시 켜도 통신이 복구됐다.

![단일 NIC와 이중 NIC VM의 포트·접속 링크 장애별 HTTP 응답과 서버가 확인한 출발지](docs/assets/grafana-neutron-dual.png)

단일 컴퓨트 호스트에서 한 차례 실행했다. 두 게이트웨이를 감시하고 경로를 바꾼 주체는 VM 내부 스크립트다. 표는 각 단계의 판정 결과이며, 전환 도중의 요청 세 건은 아래 기록에 따로 남겼다.

[전체 12건의 관측 기록](docs/assets/neutron-dual-observations.csv) · [구성과 재현 방법](docs/NEUTRON_LAB.md#6-neutron-접속-경로-이중화) · [전환 스크립트](scenarios/neutron_dual_guest.sh) · [판정 코드](src/telconet_sentinel/neutron_dual.py)

### Python 환경과 테스트

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
pytest -q --cov=telconet_sentinel --cov-branch --cov-fail-under=80
uvicorn telconet_sentinel.main:app --reload
```

### containerlab 실험

containerlab은 Linux network namespace를 사용하므로 Windows에서는 WSL2에서 실행한다.

```bash
python -m pip install -e .
bash scenarios/link_failure_lab.sh
bash scenarios/bfd_comparison_lab.sh
bash scenarios/bfd_repeated_trials_lab.sh
bash scenarios/live_convergence_e2e.sh
bash scenarios/dual_homing_e2e.sh
bash scenarios/runtime_n1_matrix_e2e.sh
```

반복 횟수는 `TELCONET_TRIALS`로 20~30회 범위에서 바꿀 수 있다. Live E2E는 랩 배포, 장애 주입, 수렴 수집, evidence 검증과 정리까지 수행한다.

Live E2E는 장애를 주입하기 전에 `runtime-conformance.json`을 생성한다. OSPF neighbor, service route, BFD profile 중 하나라도 expectation과 다르면 non-zero로 종료한다. 검사 계약과 evidence 형식은 [Intent–Runtime 정합성 문서](docs/RUNTIME_CONFORMANCE.md)에 정리했다.

## 검증

| 계층 | 확인하는 것 |
|---|---|
| Unit | intent 검증, fault engine, path cost, OSPF/BFD·telemetry 파싱, N-1·SRLG 계산, SQLite 보존성 |
| API | 제한된 event·telemetry 입력, 감사 결과, 최신 상태 조회, 승인 상태, Prometheus metrics |
| Contract | intent–containerlab 링크, FRR 설정, telemetry runtime, dashboard, alert rule, E2E workflow 일치 |
| Integration | 원시 로그 재계산, runtime conformance, configuration fingerprint, 보고서 freshness·provenance |
| Lab E2E | 실제 FRR blackhole 수렴, 서비스 이중화, 링크 11개·전송 노드 4개 격리, 120개 route·ICMP 조건 |
| Static·Security | Ruff, strict mypy, Bash syntax, CodeQL |
| CI | branch coverage 80% gate, promtool rule test, containerlab E2E |

## 범위와 한계

- Single Area 0만 다루며 multi-area, BGP, MPLS L3VPN은 포함하지 않는다.
- 수렴 값은 로컬 containerlab과 100ms polling에서 얻은 관측 상한이다.
- 선언한 failure domain은 분석 가정이며 실제 관로·전원 분리를 조사한 결과가 아니다.
- N-1 통과는 capacity headroom, 무손실 전환, 물리 경로 독립성을 보장하지 않는다.
- 런타임 노드 장애는 대상 노드의 모든 transit interface를 admin-down한 것이며 전원·프로세스·하드웨어 고장을 재현한 것은 아니다.
- OSPF authentication, 장기 부하, 장비 vendor 간 interoperability는 검증하지 않았다.
- Prometheus alert는 로컬 상태 지속 여부를 확인하며 Alertmanager와 on-call 연동은 포함하지 않는다.
- SQLite는 최근 수렴 run 20개만 보관하며 장기 시계열 저장소가 아니다.
- 운영 telemetry는 호스트가 `docker exec`로 6대 FRR을 순차 조회하는 1초 polling 방식이다. gNMI streaming이나 상용 NMS 수집 경로를 구현한 것은 아니다.
- API의 telemetry SQLite는 최근 snapshot 120개만 보관한다. 장기 시계열은 1일 retention으로 실행하는 로컬 Prometheus 범위에 한정된다.

## 저장소와 문서

```text
telconet-sentinel/
├── lab/                       # containerlab topology, intent, FRR 설정
├── scenarios/                 # 장애·반복·live E2E 자동화
├── evidence/                  # 원시 로그와 재계산된 JSON
├── src/telconet_sentinel/     # topology, fault audit, API, parser, metrics
├── observability/             # Prometheus와 Grafana provisioning
├── tests/                     # unit·API·contract·integration tests
└── docs/                      # 설계 문서와 runbook
```

- [OSPF 설계](docs/OSPF_DESIGN.md)
- [N-1 링크·노드 설계 감사](docs/N1_DESIGN_AUDIT.md)
- [SRLG·Failure Domain 설계 감사](docs/SRLG_DESIGN_AUDIT.md)
- [Intent schema와 fault model](docs/INTENT_MODEL.md)
- [시스템 아키텍처와 신뢰 경계](docs/ARCHITECTURE.md)
- [운영 텔레메트리 수집·지표·실행 방법](docs/TELEMETRY.md)
- [Intent–Runtime 정합성 검사](docs/RUNTIME_CONFORMANCE.md)
- [실험 분석 결과 보고서](docs/ANALYSIS_REPORT.md)
- [재생성 가능한 실험 보고서](docs/EXPERIMENT_REPORT.md)
- [링크 장애 실험 Runbook](docs/RUNBOOK_LINK_FAILURE.md)
- [수렴 상태와 알림 Runbook](docs/RUNBOOK_ALERTS.md)

기술 스택은 containerlab 0.79.0, FRRouting 10.7.0, Python, FastAPI, Pydantic, Prometheus 3.14.0, Grafana 13.1.0, Docker와 GitHub Actions이다. BFD와 OSPF 설정은 [FRRouting BFD 문서](https://docs.frrouting.org/en/latest/bfd.html)와 [FRRouting OSPF 문서](https://docs.frrouting.org/en/latest/ospfd.html)를 참고했다.
