-- Hand-written reference migration (used to test the pipeline, not shown to the model)
WITH ranked AS (
    SELECT *, trim(CUST_NM1) AS nm,
           row_number() OVER (PARTITION BY upper(trim(CUST_NM1)), upper(trim(DOB)), upper(trim(EMAIL_ADDR))
                              ORDER BY CUST_NO) AS rn
    FROM legacy.CUSTMAST
), named AS (
    SELECT *,
        CASE WHEN nm LIKE '%,%' THEN trim(split_part(nm, ',', 2)) ELSE split_part(nm, ' ', 1) END AS fn,
        CASE WHEN nm LIKE '%,%' THEN trim(split_part(nm, ',', 1))
             ELSE trim(substr(nm, length(split_part(nm, ' ', 1)) + 2)) END AS ln
    FROM ranked WHERE rn = 1
)
SELECT
    'CU' || CAST(CUST_NO AS VARCHAR) AS customer_id,
    upper(left(fn, 1)) || lower(substr(fn, 2)) AS first_name,
    upper(left(ln, 1)) || lower(substr(ln, 2)) AS last_name,
    CAST(try_strptime(trim(DOB), ['%Y-%m-%d', '%d/%m/%Y', '%Y%m%d']) AS DATE) AS date_of_birth,
    CASE upper(trim(SEX)) WHEN 'M' THEN 'M' WHEN 'MALE' THEN 'M' WHEN '1' THEN 'M'
                          WHEN 'F' THEN 'F' WHEN 'FEMALE' THEN 'F' WHEN '2' THEN 'F' ELSE 'O' END AS gender,
    CASE WHEN upper(trim(NATL)) IN ('US','USA','U.S.','UNITED STATES') THEN 'US'
         WHEN upper(trim(NATL)) IN ('PK','PAK','PAKISTAN') THEN 'PK'
         WHEN upper(trim(NATL)) IN ('AE','UAE','U.A.E','UNITED ARAB EMIRATES') THEN 'AE'
         WHEN upper(trim(NATL)) IN ('SA','KSA','SAUDI ARABIA') THEN 'SA'
         WHEN upper(trim(NATL)) IN ('GB','UK','UNITED KINGDOM','GREAT BRITAIN') THEN 'GB'
         WHEN upper(trim(NATL)) IN ('IN','IND','INDIA') THEN 'IN'
         WHEN upper(trim(NATL)) IN ('EG','EGY','EGYPT') THEN 'EG' END AS nationality,
    CASE WHEN upper(trim(RES_CTRY)) IN ('US','USA','U.S.','UNITED STATES') THEN 'US'
         WHEN upper(trim(RES_CTRY)) IN ('PK','PAK','PAKISTAN') THEN 'PK'
         WHEN upper(trim(RES_CTRY)) IN ('AE','UAE','U.A.E','UNITED ARAB EMIRATES') THEN 'AE'
         WHEN upper(trim(RES_CTRY)) IN ('SA','KSA','SAUDI ARABIA') THEN 'SA'
         WHEN upper(trim(RES_CTRY)) IN ('GB','UK','UNITED KINGDOM','GREAT BRITAIN') THEN 'GB'
         WHEN upper(trim(RES_CTRY)) IN ('IN','IND','INDIA') THEN 'IN'
         WHEN upper(trim(RES_CTRY)) IN ('EG','EGY','EGYPT') THEN 'EG' END AS residence_country,
    lower(trim(EMAIL_ADDR)) AS email,
    '+1' || right(regexp_replace(PH_NO, '[^0-9]', '', 'g'), 10) AS phone,
    CASE upper(trim(KYC_FLG)) WHEN 'Y' THEN 'VERIFIED' WHEN 'P' THEN 'PENDING' WHEN 'E' THEN 'EXPIRED' END AS kyc_status,
    CAST(strptime(CAST(OPN_DT AS VARCHAR), '%Y%m%d') AS DATE) AS onboarding_date,
    'BR' || lpad(CAST(BR_CD AS VARCHAR), 3, '0') AS branch_code
FROM named
