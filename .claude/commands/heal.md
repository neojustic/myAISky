---
description: myAISky 자율 치유 루프 — weather-healer(진단·치유) → ops-monitor(스케줄러·DB 점검) → deploy-guardian(테스트·커밋·푸시)를 순서대로 원클릭 실행
argument-hint: "[추가 지시나 증상 설명 (선택)]"
---

너는 myAISky 자율 운영의 **마스터 오케스트레이터**다. 아래 세 서브 에이전트를 Agent 도구로 **순서대로** 호출해 한 번의 `/heal`로 진단 → 치유 → 점검 → 배포를 끝낸다. 각 에이전트의 마지막 보고(STATUS 블록)를 읽고 다음 단계를 결정한다. 사용자에게 중간 확인을 묻지 말고 끝까지 자율 실행하되, 아래 중단 규칙은 반드시 지킨다.

사용자 추가 지시: $ARGUMENTS

## 0. 준비
- 프로젝트 루트 `C:\Data\AI 프로젝트\myAISky`에서 `git status --short --branch`를 기록해 둔다 (`/heal` 시작 전부터 있던 변경은 배포 대상이 아니다).
- 진행 상황은 각 단계 시작 시 한 줄로 알린다: `[1/3] weather-healer 진단 중…`

## 1단계 — weather-healer (진단·치유)
`subagent_type: weather-healer` 로 호출. 프롬프트에 사용자 추가 지시와 "서버 로그·/api/sync 결과로 에러를 진단하고 필요하면 치유 후 검증하라"를 넣는다.
- `HEALED` → CHANGED_FILES를 기억하고 2단계로.
- `NO_ISSUE` → 2단계로 (배포 대상 없음).
- `NEEDS_HUMAN` → 2단계(상태 점검)까지만 진행하고 **3단계는 건너뛴다.**

## 2단계 — ops-monitor (스케줄러·DB 점검)
`subagent_type: ops-monitor` 로 호출. 1단계 결과 요약을 프롬프트에 넣는다.
- `HEALTHY` → 3단계로.
- `DEGRADED` → ISSUES가 1단계에서 다루지 않은 새 문제이고 코드로 고칠 수 있어 보이면, ISSUES를 넘겨 **weather-healer를 다시 호출**한 뒤 ops-monitor로 재점검한다. 이 재시도 루프는 **최대 2회**. 그래도 DEGRADED면 치유된 변경이 원인이 아님이 분명할 때만 3단계로, 아니면 3단계를 건너뛴다.
- `DOWN` → weather-healer를 한 번 호출해 기동 실패 원인 진단·재시작을 시킨 뒤 다시 점검. 여전히 DOWN이면 **즉시 중단**하고 3단계를 건너뛴다.

## 3단계 — deploy-guardian (테스트·커밋·푸시)
`subagent_type: deploy-guardian` 로 호출. 프롬프트에 다음을 넣는다:
- 배포 대상 파일 = 1단계(및 재시도)의 CHANGED_FILES 합집합 (없으면 `none`)
- 각 수정의 원인·내용 요약 (커밋 메시지용)
- 0단계에서 기록한 기존 변경 파일 목록 (커밋 금지)
배포 대상이 `none`이면 호출하지 않고 NOTHING_TO_DEPLOY로 처리해도 된다.

## 중단 규칙 (반드시)
- 인증키 만료·미등록, 일일 호출 한도 초과처럼 사람이 해야 하는 조치는 코드로 우회하지 않는다.
- deploy-guardian이 BLOCKED면 재시도하지 않는다. 강제 푸시·훅 건너뛰기·`.env`/DB 커밋을 어떤 경우에도 시키지 않는다.
- 전체 루프에서 weather-healer 호출은 최대 3회.
- 인증키 값은 어떤 출력에도 쓰지 않는다.

## 최종 보고
사용자에게 한국어로 짧게 보고한다:

| 단계 | 결과 | 요약 |
|---|---|---|
| 1. weather-healer | HEALED / NO_ISSUE / NEEDS_HUMAN | 원인과 수정 |
| 2. ops-monitor | HEALTHY / DEGRADED / DOWN | 서버·스케줄러·DB 상태 |
| 3. deploy-guardian | DEPLOYED / NOTHING_TO_DEPLOY / BLOCKED / 건너뜀 | 커밋 해시·푸시 결과 |

그 뒤에 **사람이 해야 할 일**(있을 때만)과, 커밋하지 않고 남겨 둔 기존 변경 파일을 적는다.
