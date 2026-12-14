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

## 4. 정리

기존 VM을 썼다면 프로브를 종료하고 추가한 서비스 경로와 테스트 주소를 제거한 뒤 해당 포트를 분리한다. 새로 만든 전용 VM은 실험을 마친 뒤 삭제할 수 있다. 이 데모 전용 포트·서브넷·네트워크를 정리하고 `sudo containerlab destroy --topo lab/telconet-neutron.generated.clab.yml`을 실행한다. 예비 환경을 원복할 때는 설정에서 이 데모의 `telconet` 매핑만 제거하고, 다른 연결이 없는 것을 확인한 뒤 전용 `br-telconet`을 제거한다.
