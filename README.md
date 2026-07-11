# hankyung-industry-dashboard

한국경제 `업종등락` 페이지를 읽어 아래 항목을 표시합니다.

- 강한 업종 TOP 5
- 약한 업종 WORST 5
- 업종별 등락률 가로 막대 차트

## 파일 구성

- `update.py` : 한국경제 업종등락 페이지에서 데이터 수집
- `index.html` : GitHub Pages 대시보드 화면
- `data.json` : 초기 데이터 파일
- `.github/workflows/update.yml` : 자동 갱신 및 배포

## 설치 방법

1. 새 GitHub Public 저장소 생성
2. 이 압축파일의 내용을 전부 업로드
3. `Settings → Pages → Source`를 `GitHub Actions`로 설정
4. `Actions → 한경 업종등락 자동 갱신 → Run workflow`
5. 배포된 GitHub Pages 주소를 노션 `/embed`로 삽입

## 자동 갱신

- 한국시간 기준 매일 30분마다 실행
