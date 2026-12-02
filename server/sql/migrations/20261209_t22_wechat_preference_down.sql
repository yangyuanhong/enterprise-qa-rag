-- T22 回滚：删除微信显式偏好表（应用回滚前先停止写入该表的后端进程）。
DROP TABLE IF EXISTS t_wechat_preference;
