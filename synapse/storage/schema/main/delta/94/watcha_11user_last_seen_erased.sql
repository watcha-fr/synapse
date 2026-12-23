DELETE FROM watcha_user_last_seen WHERE user_id IN (SELECT user_id FROM erased_users);
