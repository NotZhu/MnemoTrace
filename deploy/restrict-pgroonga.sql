-- 底层命令可直接访问索引，须由数据库管理员专用。
REVOKE EXECUTE ON FUNCTION
    public.pgroonga_command(text),
    public.pgroonga_command(text, text[])
FROM PUBLIC;
