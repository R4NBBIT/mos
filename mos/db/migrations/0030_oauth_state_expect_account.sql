-- 비밀번호 다시 정하기(reset): 잠금 화면에서 고른 계정. 다른 디스코드 계정으로 승인하면 거절한다(2026-12-17).
ALTER TABLE oauth_state ADD COLUMN expect_account_id INTEGER;
