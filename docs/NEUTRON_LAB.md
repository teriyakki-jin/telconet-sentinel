# OpenStack VM에서 TelcoNet 우회 경로 확인

OpenStack VM에서 서비스 `10.20.0.10`에 ICMP를 보내고, 액세스–집선 링크를 격리했을 때 FRR의 서비스 경로가 `30 → 140 → 30`으로 바뀌는지 확인한다. Horizon에서는 VM의 Neutron 연결을, Grafana에서는 FRR 상태를, VM 콘솔에서는 ICMP 응답을 확인한다.

```text
Nova VM (10.10.1.20)
  ↔ Neutron flat provider network (telconet)
  ↔ 전용 OVS 브리지 (br-telconet)
  ↔ access1:eth3 (10.10.1.1) ↔ FRR 전송망 ↔ 서비스 (10.20.0.10)
```

기존 `client-a`(`10.10.1.10`)도 같은 브리지에 연결된다. 생성기는 기본 토폴로지의 Customer A 링크 하나만 바꾼다. FRR 설정과 컨테이너 이름이 같아서 기존 운영 수집기를 함께 실행할 수 있다. 이 데모의 VM 측정 결과는 기본 Containerlab 실험과 별도로 기록한다.

## 1. 전용 Linux 환경 준비

- Nova compute, ML2/OVN, Open vSwitch, Containerlab, **해당 Linux 호스트의 Docker Engine**이 필요하다. 이 절차는 OpenStack VM이 Containerlab과 같은 compute에서 실행되는 단일 호스트 구성을 대상으로 한다. Horizon과 해당 테스트 프로젝트에 범위가 지정된 관리자 CLI로 작업한다.
- `br-telconet`은 이 데모의 OVS 브리지다. 관리 NIC나 물리 NIC에 연결하지 않는다. 같은 이름의 브리지나 `telconet` physnet 매핑이 이미 있다면 용도를 확인하고, 다른 용도로 쓰이는 경우 중단한다.
- 기존 `clab-telconet-sentinel-*` 랩이 없는 호스트에서 시작한다. 생성한 토폴로지는 기본 랩과 같은 이름을 사용한다. OpenStack을 새로 설치한다면 전용 Linux 호스트나 VM에 설치한다. [DevStack 설치 범위](https://docs.openstack.org/devstack/latest/)

Neutron ML2의 `[ml2_type_flat]` 설정에서 `telconet` physnet을 허용한다. `flat_networks = *`이면 이미 허용돼 있다. 목록을 쓰는 환경이면 기존 항목을 보존하고 `telconet`을 추가한 뒤 OpenStack 배포 방식에 맞춰 적용한다. 같은 compute에서 OVS 브리지를 생성한다.

```bash
sudo ovs-vsctl add-br br-telconet
sudo ovs-vsctl --if-exists get Open_vSwitch . external_ids:ovn-bridge-mappings
```

위 출력에 `telconet:br-telconet`을 추가한다. 기존 매핑이 있다면 쉼표로 구분된 전체 값을 사용한다. 예를 들어 기존 매핑이 `public:br-ex`이면 `TELCONET_OVN_MAPPINGS='public:br-ex,telconet:br-telconet'`이다. 기존 매핑이 비어 있으면 `TELCONET_OVN_MAPPINGS='telconet:br-telconet'`이다.

```bash
sudo ovs-vsctl set Open_vSwitch . "external_ids:ovn-bridge-mappings=${TELCONET_OVN_MAPPINGS:?}"
sudo ovs-vsctl get Open_vSwitch . external_ids:ovn-bridge-mappings
```

[Neutron OVN provider network](https://docs.openstack.org/neutron/latest/admin/ovn/refarch/provider-networks.html) · [Containerlab OVS bridge](https://containerlab.dev/manual/kinds/ovs-bridge/)

## 2. FRR 랩과 Neutron 테스트 포트 연결

저장소 루트에서 실행한다. 상대 경로 FRR 설정을 읽을 수 있도록 생성 파일을 기본 토폴로지와 같은 `lab/` 디렉터리에 둔다.

```bash
uv run python -m telconet_sentinel.neutron_lab > lab/telconet-neutron.generated.clab.yml
sudo containerlab deploy --topo lab/telconet-neutron.generated.clab.yml
sudo ovs-vsctl list-ports br-telconet
```

브리지에 `ts-ac1`, `ts-cli1`이 표시되는지 확인한다. 생성기는 YAML을 출력하는 도구이며, 배포와 OpenStack 리소스 생성은 별도 명령이다.

같은 테스트 프로젝트에서 네트워크와 고정 IP 포트를 생성한다. 테스트 VM은 이 브리지가 있는 compute에 있어야 한다. 포트의 security group은 테스트 ICMP의 송신과 응답을 허용해야 한다.

```bash
openstack network create --internal --no-share \
  --provider-network-type flat --provider-physical-network telconet \
  telconet-access-a

openstack subnet create --network telconet-access-a \
  --subnet-range 10.10.1.0/24 --gateway none --no-dhcp \
  --allocation-pool start=10.10.1.20,end=10.10.1.29 telconet-access-a-v4

openstack port create --network telconet-access-a \
  --fixed-ip subnet=telconet-access-a-v4,ip-address=10.10.1.20 telconet-vm-a
```

자동 실험은 Nova 콘솔에서 `TELCONET_NOVA_ICMP`로 시작하는 응답을 읽는다. 아래 프로브는 테스트 NIC에 고정 IP와 서비스 경로를 설정하고, 1초마다 보낸 ICMP의 출력을 UTC 시각과 함께 시리얼 콘솔에 남긴다.

```bash
PROBE_SCRIPT=$(mktemp)
cat >"$PROBE_SCRIPT" <<'PROBE'
#!/bin/sh
set -eu

interface=${1:-}
if [ -z "$interface" ]; then
    for entry in /sys/class/net/*; do
        candidate=${entry##*/}
        [ "$candidate" = lo ] && continue
        [ -z "$interface" ] || exit 1
        interface=$candidate
    done
fi
[ -n "$interface" ] && [ "$interface" != lo ] || exit 1

exec >/dev/ttyS0 2>&1
ip link set dev "$interface" up
ip addr replace 10.10.1.20/24 dev "$interface"
ip route replace 10.20.0.0/24 via 10.10.1.1 dev "$interface" src 10.10.1.20
printf 'TELCONET_NOVA_PROBE_READY '
ip route get 10.20.0.10
ping -I 10.10.1.20 -i 1 10.20.0.10 | while IFS= read -r line; do
    printf 'TELCONET_NOVA_ICMP %s %s\n' "$(date -u +%FT%TZ)" "$line"
done
PROBE
```

**전용 CirrOS VM을 새로 만드는 경우** 활성 CirrOS 이미지와 테스트 flavor를 각각 `CIRROS_IMAGE`, `TEST_FLAVOR`로 지정한다. 테스트 포트 한 개와 config drive로 부팅한다. DHCP를 끈 서브넷에서는 CirrOS가 네트워크 초기화를 마치고 프로브를 시작할 때까지 기다린다.

```bash
TEST_PORT_ID=$(openstack port show telconet-vm-a -f value -c id)
TEST_VM_ID=$(openstack server create --image "${CIRROS_IMAGE:?}" --flavor "${TEST_FLAVOR:?}" \
  --port "$TEST_PORT_ID" --config-drive true --user-data "$PROBE_SCRIPT" \
  telconet-nova-probe -f value -c id)
```

**기존 테스트 VM을 쓰는 경우** `openstack server add port "${TEST_VM_ID:?}" telconet-vm-a`로 포트를 연결하고, 프로브 파일을 VM에 `~/telconet-neutron-probe.sh`로 복사한다. VM에서 새 포트의 MAC 주소를 `ip -br link`로 대조하고, 그 NIC의 이름을 `TELCONET_NIC`로 지정한다. 기존 관리망이나 서비스 경로가 `10.10.1.0/24` 또는 `10.20.0.0/24`와 겹치면 다른 테스트 VM을 사용한다. 시리얼 콘솔이 연결된 VM에서 `sudo sh ~/telconet-neutron-probe.sh "${TELCONET_NIC:?}"`를 실행한 상태로 실험을 진행한다.

Horizon의 **Project → Network → Network Topology**에서 VM과 `telconet-access-a` 연결을 확인한다. `openstack port show telconet-vm-a`의 상태는 `ACTIVE`, 고정 IP는 `10.10.1.20`이어야 한다. `openstack console log show --lines 30 "$TEST_VM_ID"`에서 `TELCONET_NOVA_ICMP` 줄에 `bytes from 10.20.0.10`이 나타나는지 확인한다.

## 3. 자동 실험으로 우회와 원복 검증

Linux 랩 호스트에서 `docker compose up -d --build`로 기존 관측 스택을 기동한 후, Docker 소켓에 접근할 수 있는 계정에서 `uv run telconet-telemetry --config lab/telemetry-targets.yml --api-url http://127.0.0.1:18000`로 운영 수집기를 실행한다. 호스트에서 [Live Telemetry](http://127.0.0.1:3000/d/telconet-live-telemetry)의 `ACCESS1 ROUTE`가 `30`이고 VM ping이 응답하는지 확인한다. 원격 Linux 호스트라면 기존 관리 접속으로 Grafana의 loopback에 접근한다.

VM의 프로브와 수집기를 켠 상태에서, 전용 Linux 호스트의 저장소 루트에서 실행한다. `openstack` CLI에는 테스트 프로젝트의 인증을 설정한다. 실험은 같은 호스트의 `127.0.0.1:9090`에서 Prometheus 원본을 읽는다. `--sudo`는 로컬 OVS·Docker 명령에 `sudo -n`을 적용한다. 이미 해당 명령을 실행할 권한이 있다면 이 옵션을 생략한다.

```bash
uv run python -m telconet_sentinel.neutron_failover \
  --server "${TEST_VM_ID:?}" --port telconet-vm-a --sudo
```

실험은 해당 VM과 Neutron 포트의 연결, 전용 OVS 브리지, 현재 FRR 경로부터 검사한다. 호스트에서 실행을 잠근 뒤 `access1:eth1`을 내려 경로를 전환한다. 각 단계에서 설치된 OSPF 경로를 확인하고, Nova 콘솔을 다시 읽어 처음 읽은 응답보다 VM 시각이 새로운 ICMP 응답을 확인한다. Prometheus에는 cost `30 → 140 → 30`이 기록돼야 한다. 오류가 나거나 `SIGINT`·`SIGTERM`으로 중단하면 인터페이스를 원복하고 관리 상태가 `UP`인지 검사한다. 이번 실험의 검증 범위는 링크 단절 시 경로 전환과 VM ICMP 통신 복구다.

실행마다 `artifacts/neutron-failover/` 아래 새 디렉터리에 파일을 저장한다. `--artifacts ROOT`로 저장 위치를 지정할 수 있다.

| 파일 | 확인할 내용 |
|---|---|
| `summary.json` | 단계별 결과와 실행 상태, VM 응답 시각과 랩 호스트 관측 시각 |
| `route-{primary,backup,restored}.json` | FRR에서 설치된 서비스 경로의 cost와 다음 홉 |
| `ping-{primary,backup,restored}.log` | Nova 콘솔의 시각이 포함된 ICMP 응답 원문 |
| `prometheus-access1-route-metric.json` | 1초 간격으로 조회한 `access1`의 서비스 경로 cost |
| Nova·Neutron JSON | VM과 포트 바인딩을 검증한 필드 |

Horizon의 포트 상태는 VM과 Neutron 연결을 보여준다. FRR transit 장애 중에도 이 연결은 유지될 수 있으므로 서비스 도달 여부는 VM의 ICMP 응답으로 확인한다.

## 4. 장애 구간을 구분하는 실험

같은 서비스에 접속하는 두 단말을 비교한다. Nova 진단 VM은 Neutron 포트를 거치고, `client-a`는 같은 OVS 브리지에 직접 붙는다. 두 단말은 `access1:eth3`을 공유한다. 진단 VM은 포트를 꺼도 결과를 읽을 수 있도록 libvirt 시리얼 콘솔로 통신한다.

### 준비

1~2절에서 구성한 전용 Linux 호스트, FRR 랩, `telconet-access-a` 네트워크와 서브넷을 사용한다. 이 실험에는 전용 CirrOS VM 한 대와 비어 있는 `10.10.1.21`이 필요하다. 3절의 연속 ping VM(`.20`)과 함께 실행할 수 있다. `virsh`가 같은 호스트의 `qemu:///system`에 연결되고, VM UUID로 시리얼 콘솔에 접근할 수 있어야 한다.

저장소 루트에서 최초 한 번 진단용 포트와 VM을 만든다. `CIRROS_IMAGE`와 `TEST_FLAVOR`에 랩에서 사용하는 이미지와 flavor를 지정한다. 실측에는 CirrOS 0.6.3과 1 vCPU, RAM 256 MiB의 VM을 사용했다.

```bash
DIAG_PORT_ID=$(openstack port create --network telconet-access-a \
  --fixed-ip subnet=telconet-access-a-v4,ip-address=10.10.1.21 \
  telconet-diag-a -f value -c id)
openstack server create --image "${CIRROS_IMAGE:?}" --flavor "${TEST_FLAVOR:?}" \
  --port "${DIAG_PORT_ID:?}" --config-drive true \
  --user-data scenarios/neutron_guest.sh telconet-nova-diag
openstack console log show --lines 30 telconet-nova-diag | grep TELCONET_DIAG_READY
```

콘솔에서 `TELCONET_DIAG_READY`를 확인한 뒤 실행한다. 이 VM은 단일 NIC의 이름이 `eth0`인 구성으로, [부팅 스크립트](../scenarios/neutron_guest.sh)가 시리얼 입력을 전용 검사에 사용한다. 다른 콘솔 세션은 먼저 종료한다.

```bash
uv run python -m telconet_sentinel.neutron_isolation --sudo
```

실험은 진단용 VM과 포트의 ID, 연결 관계, 고정 IP, OVS 브리지, 컨테이너 소속을 확인한다. `--sudo`는 Docker, OVS, virsh에만 `sudo -n`을 적용한다. 같은 호스트에서 3절과 4절의 실험이 겹치지 않도록 잠금을 공유한다.

### 관측 결과

각 행은 같은 랩에서 한 번씩 재현한 결과다. VM의 게이트웨이는 `10.10.1.1`, 두 단말의 서비스 목적지는 `10.20.0.10`이다.

| 조작 | Neutron 상태 | access1 cost | VM → 게이트웨이 | VM → 서비스 | client-a → 서비스 |
|---|---|---:|---|---|---|
| 정상 | ACTIVE | 30 | 성공 | 성공 | 성공 |
| 주 링크 eth1 비활성화 | ACTIVE | 140 | 성공 | 성공 | 성공 |
| 고객 접속 링크 eth3 비활성화 | ACTIVE | 30 | 실패 | 실패 | 실패 |
| 진단 VM 포트 비활성화 | DOWN | 30 | 실패 | 실패 | 성공 |
| VM 서비스 대역 정적 경로 제거 | ACTIVE | 30 | 성공 | 실패 | 성공 |

주 링크를 내렸을 때 FRR은 `eth2`의 다음 홉 `10.0.1.3`을 선택했다. 나머지 세 장애에서는 `eth1`의 `10.0.1.1`을 유지했다. 모든 장애를 하나씩 원복한 뒤 OSPF cost 30과 세 가지 ping 성공을 다시 확인했다.

[판정 함수](../src/telconet_sentinel/neutron_isolation.py)는 포트 관리 상태와 운영 상태, FRR 인터페이스, 설치된 경로와 다음 홉, VM 경로, 세 가지 ping 결과를 대조한다. 관측값이 미리 정의한 단일 장애 패턴과 맞지 않으면 `inconclusive`로 기록한다. 검사 요청마다 고유한 값을 넣고 해당 값이 포함된 응답만 받는다. 시리얼 응답이 없으면 실험 자체가 실패한다.

VM 내부에서는 목적지별로 두 차례 ping을 시도하고 명령의 성공 여부를 기록한다. 정적 경로 제거 단계에서는 VM이 검사 직후 경로를 복구하고 그 결과까지 콘솔로 보낸다. 대조군 검사는 이어서 실행한다. 이 표는 단계별 도달성을 보여주며, 지연이나 손실률을 산출하는 데 쓰지 않는다.

### 실행 기록과 Grafana

`artifacts/neutron-isolation/run-*/summary.json`에 정상 상태 1건, 장애 4건, 원복 4건을 기록한다. 각 단계의 `attempt-*` 폴더에는 Neutron 포트, FRR 링크·경로, VM 응답과 대조군 로그가 남는다. 중간에 실패하면 완료된 단계와 오류를 확인할 수 있다.

성공한 실행의 `grafana-dashboard.json`은 해당 실행 시점의 보고서다. Grafana에서 가져오거나, 저장소의 Compose 환경에서 아래처럼 파일을 배치한다. `RUN_DIR`에는 CLI가 출력한 실행 경로를 지정한다.

```bash
install -m 0644 "${RUN_DIR:?}/grafana-dashboard.json" \
  observability/grafana/dashboards/neutron-isolation.json
```

[Grafana 측정 보고서](http://127.0.0.1:3000/d/telconet-neutron-isolation) · [실행 화면](assets/grafana-neutron-isolation.png)

## 5. TCP 연결과 HTTP 서비스 복구

서비스 주소는 `10.20.0.10:18080/healthz`다. 진단 VM이 ping과 새 curl 프로세스를 함께 실행한다. 매 회차에 curl로 새 TCP 연결을 만들고, HTTP 상태 코드가 200이며 본문이 `telconet-ready`인지 확인한다. 네트워크가 끊겨도 Linux 호스트는 libvirt 시리얼 콘솔로 결과를 받는다.

### 측정 VM 만들기

1~2절에서 구성한 같은 컴퓨트 호스트에서 실행한다. 기존 VM은 부팅 시 등록된 검사만 지원하므로 이 실험은 `10.10.1.22`를 쓰는 별도 CirrOS VM을 사용한다. 이미지에 `curl`과 `ping`이 필요하다. `CIRROS_IMAGE`와 `TEST_FLAVOR`를 지정하고, 진단 포트와 VM을 최초 한 번만 만든다.

```bash
SERVICE_PORT_ID=$(openstack port create --network telconet-access-a \
  --fixed-ip subnet=telconet-access-a-v4,ip-address=10.10.1.22 \
  telconet-service-a -f value -c id)
openstack server create --image "${CIRROS_IMAGE:?}" --flavor "${TEST_FLAVOR:?}" \
  --port "${SERVICE_PORT_ID:?}" --config-drive true \
  --user-data scenarios/neutron_service_guest.sh telconet-nova-service
openstack console log show --lines 30 telconet-nova-service | grep TELCONET_HTTP_READY
```

VM 콘솔에서 준비 신호를 확인한다. Neutron 보안 그룹은 서비스 대역으로의 ICMP와 TCP 18080 송신을 허용해야 한다. 저장소 루트에서 Compose의 `api` 컨테이너가 실행 중인지 확인하고 아래 명령을 실행한다.

```bash
uv run python -m telconet_sentinel.neutron_service --sudo
```

실험용 HTTP 서버는 Compose API의 로컬 Python 이미지를 재사용하고, `service-host`의 네트워크 네임스페이스에 연결한다. 서버 상태는 컨테이너의 표준 입력으로 제어한다. 실험이 끝나면 임시 서버가 종료된다.

### 측정 기준

- `transit`과 `access`에서는 각각 `access1:eth1`과 `access1:eth3`을 내린다. 전자는 OSPF 우회를, 후자는 고객 접속 단절을 검증한다.
- `listener`에서는 TCP 리스너를 닫는다. `application`에서는 리스너를 열어 둔 채 HTTP 503을 반환하도록 설정한다.
- `tcp_ok`는 새 curl 요청에서 `num_connects=1`인 경우다. `http_ok`는 curl 종료 상태, HTTP 코드, 본문 검사를 모두 통과한 경우다. 연결 시간 제한은 2초, 전체 요청 제한은 3초다.
- `connect_ms`와 `request_ms`는 개별 curl 시도의 연결 시간과 전체 소요 시간이다. `first_success_ms`는 원복 명령을 시작할 때부터 호스트가 각 성공을 처음 확인할 때까지의 관측 상한이다. Docker 명령과 FRR 조회, 시리얼 통신 및 재시도 대기가 포함된다. 한 회차의 결과를 묶어 받으므로 같은 회차에 성공한 항목은 시각이 같다. 장애 중 성공을 유지한 항목은 원복 후 다시 확인한 시각이다.

`artifacts/neutron-service/run-*/` 아래에 실행 요약, 단계별 FRR 경로, VM 응답 원문과 HTTP 서버 로그를 저장한다. 성공한 실행의 `grafana-dashboard.json`은 4절과 같은 방법으로 `observability/grafana/dashboards/neutron-service.json`에 배치한다.

### 실측 결과

2026년 12월 17일 단일 호스트에서 한 차례 실행했다. 초기 정상 상태에서는 ICMP와 새 TCP 연결이 모두 성공했고 HTTP 200과 예상 본문을 확인했다.

| 실험 중 조작 | OSPF cost | ICMP | 새 TCP 연결 | HTTP | 원복 명령 후 첫 HTTP 정상 응답 확인 |
|---|---:|---|---|---|---:|
| 주 링크 단절 | 140 | 성공 | 성공 | 200 | 1,871 ms |
| 접속 링크 단절 | 30 | 실패 | 시간 초과 | 응답 없음 | 1,521 ms |
| TCP 리스너 종료 | 30 | 성공 | 연결 실패 | 응답 없음 | 1,621 ms |
| 애플리케이션 응답 변경 | 30 | 성공 | 성공 | 503 | 1,481 ms |

주 링크 원복 뒤 첫 검사에서는 cost 140인 상태로 HTTP 200을 확인했다. 다음 검사에서 cost 30을 확인한 시점은 원복 명령을 시작한 뒤 4,078 ms였다. 첫 번째 검사는 우회 경로에서 서비스가 동작한 기록이며, 두 번째 검사에서 주 경로 복귀까지 확인했다. 두 관측값에는 검사 간격과 명령 실행 시간이 포함된다.

[Grafana 실행 화면](assets/grafana-neutron-service.png)

## 6. Neutron 접속 경로 이중화

5절에서는 `access1:eth3` 하나만 내려도 VM이 서비스에 도달하지 못했다. 같은 장애를 두고 A에만 연결한 VM과 A·B 양쪽에 연결한 VM을 비교한다.

```text
단일 NIC VM  10.10.1.22 ─┐
                         ├─ A ─ br-telconet   ─ access1:eth3 ─┐
이중 NIC VM  10.10.1.23 ─┘                                    ├─ FRR ─ 10.20.0.10:18080
             10.10.3.23 ─── B ─ br-telconet-b ─ access2:eth4 ─┘
```

Neutron에 두 개의 flat provider network를 만들고, [게스트 스크립트](../scenarios/neutron_dual_guest.sh)가 서비스 대역의 경로를 바꾼다. VM에서 각 주소로 게이트웨이를 ping한다. A가 응답하면 A, A가 실패하고 B만 응답하면 B를 선택한다. 현재와 다른 경로가 두 번 연속 선택될 때만 전환한다. 모두 실패하면 마지막 경로를 남겨 둔다. 각 검사에 걸리는 시간이 달라서 두 번의 검사가 항상 2초를 뜻하지는 않는다.

### B 네트워크와 접속 링크 추가

1~2절 실습 환경과 5절의 단일 NIC VM을 그대로 쓴다. 같은 호스트에 관리망과 분리된 `br-telconet-b`를 추가한다. 1절처럼 ML2에서 `telconet-b`도 허용하고 기존 설정은 보존한다. 이 랩에서는 `flat_networks = public,telconet,telconet-b`를 적용하고 `devstack@neutron-api`를 재시작했다.

아래 명령은 저장소 루트에서 Bash로 실행한다. `access2:eth3`은 기존 `client-b`가 사용하므로 비어 있는 `eth4`를 쓴다. 이 링크와 FRR 설정은 실행 중인 컨테이너에만 적용되므로 랩을 재배포하면 다시 연결해야 한다.

```bash
set -eo pipefail
mapping=$(sudo ovs-vsctl get Open_vSwitch . external_ids:ovn-bridge-mappings | tr -d '"')
[[ ,$mapping, == *,telconet:br-telconet,* && ,$mapping, != *,telconet-b:* ]]
sudo ovs-vsctl add-br br-telconet-b -- set Open_vSwitch . \
  "external_ids:ovn-bridge-mappings=$mapping,telconet-b:br-telconet-b"

r=clab-telconet-sentinel-access2
pid=$(sudo docker inspect -f '{{.State.Pid}}' "$r")
test "$pid" -gt 1
if sudo docker exec "$r" ip link show eth4 2>/dev/null; then exit 1; fi
sudo ip link add ts-ac2 type veth peer name ts-b-peer
sudo ip link set ts-b-peer netns "$pid"
sudo docker exec "$r" ip link set dev ts-b-peer name eth4
sudo ovs-vsctl add-port br-telconet-b ts-ac2
sudo ip link set dev ts-ac2 up
sudo docker exec "$r" ip link set dev eth4 up
sudo docker exec "$r" vtysh -c 'configure terminal' -c 'interface eth4' \
  -c 'ip address 10.10.3.1/24' -c 'ip ospf area 0.0.0.0' -c 'exit' \
  -c 'router ospf' -c 'passive-interface eth4'
sudo docker exec clab-telconet-sentinel-core1 vtysh -c 'show ip route 10.10.3.0/24'
```

### 전용 포트와 이중 NIC VM 생성

동일한 테스트 프로젝트에서 두 포트를 만들고 MAC 주소를 스크립트에 넣는다. 인터페이스가 열거되는 순서에 의존하지 않는다. 두 포트 모두 게이트웨이와 서비스 대역으로 ICMP를 보내고 TCP 18080에 접속할 수 있어야 한다.

```bash
openstack network create --internal --no-share --provider-network-type flat \
  --provider-physical-network telconet-b telconet-access-b
openstack subnet create --network telconet-access-b --subnet-range 10.10.3.0/24 \
  --gateway none --no-dhcp --allocation-pool start=10.10.3.20,end=10.10.3.29 telconet-access-b-v4
a=$(openstack port create --network telconet-access-a -f value -c id \
  --fixed-ip subnet=telconet-access-a-v4,ip-address=10.10.1.23 telconet-dual-a)
b=$(openstack port create --network telconet-access-b -f value -c id \
  --fixed-ip subnet=telconet-access-b-v4,ip-address=10.10.3.23 telconet-dual-b)
mac_a=$(openstack port show -f value -c mac_address "$a")
mac_b=$(openstack port show -f value -c mac_address "$b")
probe=$(mktemp)
sed "s/@MAC_A@/$mac_a/g; s/@MAC_B@/$mac_b/g" scenarios/neutron_dual_guest.sh > "$probe"
sh -n "$probe"
openstack server create --image cirros-0.6.3-x86_64-disk --flavor telconet-probe \
  --port "$a" --port "$b" --config-drive true --user-data "$probe" telconet-nova-dual
```

이 랩의 이미지와 flavor는 CirrOS 0.6.3, 1 vCPU, RAM 256 MiB다. 콘솔에 `TELCONET_DUAL_READY`가 찍힌 뒤 다른 콘솔 세션을 닫고 실행한다. 5절과 마찬가지로 Compose의 `api` 이미지로 임시 HTTP 서버를 띄운다.

```bash
uv run python -m telconet_sentinel.neutron_dual --sudo
```

[실험 코드](../src/telconet_sentinel/neutron_dual.py)는 VM·포트·호스트 바인딩과 두 브리지를 확인한다. 장애 주입 전 상태를 확인하고 주입한 장애만 역순으로 복구한다. VM 간 검사는 순차적으로 수행한다. 시리얼 콘솔에서 현재 요청 ID의 응답을 받지 못하면 실행을 실패로 남긴다. 콘솔 대기 한도는 90초이고 VM 내부의 TCP 연결 제한은 2초, HTTP 전체 제한은 3초다.

`artifacts/neutron-dual/run-*/` 아래에 다음 자료가 남는다.

| 파일 | 확인할 내용 |
|---|---|
| `summary.json` | 각 단계에서 조건을 만족한 관측값, 시도 번호, 시작 및 종료 시각, 실패 시 오류 |
| `change-*.json` | Neutron 포트의 관리 상태 또는 access1 링크 변경 직후의 상태 |
| `<단계>/attempt-*/` | 두 FRR 경로, 두 VM 응답 원문과 판정 결과. 대조 VM은 이중 NIC의 조건이 맞은 뒤에 검사 |
| `http-server.log` | 이중 NIC 요청 ID와 출발지 주소를 교차 검증한 서버 로그 |
| `grafana-dashboard.json` | 성공한 실행의 9개 관측값. 4절처럼 `observability/grafana/dashboards/neutron-dual.json`에 복사 |

### 단일 NIC와 비교한 결과

2026년 12월 17일 22시 12분부터 22시 15분까지(KST) 로컬 DevStack에서 한 차례 완주했다. 첫 실행은 장애 주입 전 대조 VM의 시리얼 응답을 기다리다 중단됐다. 두 번째 실행에서는 호스트의 콘솔 대기 한도만 30초에서 90초로 늘렸다. 두 VM을 비교하는 동안 FRR 수집기를 잠시 중단하고, 각 검사에서 `vtysh`로 서비스 대역의 설치 경로를 직접 읽었다. 12번 모두 access1은 cost 30, access2는 cost 50이었다.

| 조작 | 이중 NIC VM의 서버 측 출발지 | 이중 NIC HTTP | 단일 NIC HTTP |
|---|---|---|---|
| 정상 | 10.10.1.23 | 200 | 200 |
| B 포트 중단 | 10.10.1.23 | 200 | 200 |
| B 포트 복구 | 10.10.1.23 | 200 | 200 |
| A 포트 중단 | 10.10.3.23 | 200 | 200 |
| A와 B 포트 모두 중단 | 요청 도착 안 함 | TCP 시간 초과 | 200 |
| B 포트만 복구 | 10.10.3.23 | 200 | 200 |
| A 포트 복구 | 10.10.1.23 | 200 | 200 |
| access1:eth3 중단 | 10.10.3.23 | 200 | TCP 시간 초과 |
| access1:eth3 복구 | 10.10.1.23 | 200 | 200 |

포트 조작은 이중 NIC VM 전용 포트에만 적용했다. 단일 NIC VM은 같은 A 네트워크의 다른 포트를 쓴다. `access1:eth3`을 끊으면 A 네트워크의 두 VM 모두 영향을 받는다.

**전환 도중의 세 요청**도 [관측 CSV](assets/neutron-dual-observations.csv)에 포함했다. `accepted=False`는 검사 중 전환 횟수가 바뀌어 최종 판정을 보류한 행이다. 이때는 단일 NIC 대조 검사를 실행하지 않아 해당 열을 비워 두었다.

- A 포트 중단 직후 경로 조회는 A였고 ping은 실패했다. 같은 회차의 HTTP 요청은 B에서 200을 받았다. 다음 검사에서 경로와 출발지가 모두 B임을 확인했다.
- access1 접속 링크를 끊은 직후 이중 NIC VM의 첫 TCP 연결도 시간 초과가 났다. 다음 검사에서 이중 NIC VM은 B를 통해 성공했고 단일 NIC VM은 여전히 실패했다.
- 링크 원복 직후 경로 조회는 B였지만 서버가 받은 요청의 출발지는 이미 A였다. 다음 검사에서 A로 복귀했음을 확인했다.

이 실험에서 확인한 범위는 단일 호스트의 두 가상 접속망과 게스트의 자동 우회·복귀다. 게이트웨이가 살아 있는 상태의 상위망 장애나 HTTP 오류에 따라 이 스크립트가 전환하지는 않는다. Neutron 컨트롤러나 물리 호스트의 고가용성, 기존 TCP 세션 유지, 연속적인 서비스 가용성, 정확한 전환 시간은 측정하지 않았다.

[Grafana 실행 화면](assets/grafana-neutron-dual.png)

## 7. 정리

6절을 마친 뒤 이중화 구성을 더 쓰지 않으면 `telconet-nova-dual` VM을 먼저 삭제하고, 분리된 포트 `telconet-dual-a`와 `telconet-dual-b`, 서브넷 `telconet-access-b-v4`, 네트워크 `telconet-access-b` 순으로 정리한다. 이 실험에서 추가한 `ts-ac2`만 브리지에서 분리하고 veth 쌍을 제거한다. FRR에는 `eth4` 실험 설정이 남지 않게 원복하거나 랩을 재배포한다. 다른 사용자가 없는지 확인한 뒤 OVN 매핑과 ML2 허용 목록에서 이번에 추가한 `telconet-b`만 빼고 전용 브리지를 정리한다.

5절의 측정 VM `telconet-nova-service`를 더 이상 사용하지 않을 때는 해당 VM을 종료·삭제한 뒤 전용 포트 `telconet-service-a`를 삭제한다.

4절에서 만든 리소스를 정리할 때는 진단 VM `telconet-nova-diag`를 먼저 종료·삭제하고, 분리된 `telconet-diag-a` 포트를 삭제한다.

기존 VM을 썼다면 프로브를 종료하고 추가한 서비스 경로와 테스트 주소를 제거한 뒤 해당 포트를 분리한다. 새로 만든 전용 VM은 실험을 마친 뒤 삭제할 수 있다. 이 데모 전용 포트·서브넷·네트워크를 정리하고 `sudo containerlab destroy --topo lab/telconet-neutron.generated.clab.yml`을 실행한다. 예비 환경을 원복할 때는 설정에서 이 데모의 `telconet` 매핑만 제거하고, 다른 연결이 없는 것을 확인한 뒤 전용 `br-telconet`을 제거한다.
