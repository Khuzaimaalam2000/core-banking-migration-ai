SELECT
    CAST(ACCT_NO AS VARCHAR) AS account_id,
    'CU' || CAST(CUST_NO AS VARCHAR) AS customer_id,
    CASE upper(trim(ACCT_TYP_CD)) WHEN 'CA' THEN 'CURRENT' WHEN '01' THEN 'CURRENT'
         WHEN 'SA' THEN 'SAVINGS' WHEN '02' THEN 'SAVINGS'
         WHEN 'TD' THEN 'TERM_DEPOSIT' WHEN '03' THEN 'TERM_DEPOSIT' END AS product_category,
    CASE upper(trim(CCY)) WHEN '840' THEN 'USD' WHEN '826' THEN 'GBP' WHEN '784' THEN 'AED'
         WHEN '586' THEN 'PKR' WHEN '682' THEN 'SAR' WHEN '978' THEN 'EUR' ELSE upper(trim(CCY)) END AS currency,
    CAST(CUR_BAL_MINOR / 100.0 AS DECIMAL(18,2)) AS working_balance,
    CAST(strptime(trim(OPN_DT), '%d-%b-%Y') AS DATE) AS opening_date,
    CASE upper(trim(STAT_CD)) WHEN 'A' THEN 'ACTIVE' WHEN 'D' THEN 'DORMANT' WHEN 'C' THEN 'CLOSED' END AS account_status,
    'BR' || lpad(CAST(BR_CD AS VARCHAR), 3, '0') AS branch_code
FROM legacy.ACCTMAST
WHERE 'CU' || CAST(CUST_NO AS VARCHAR) IN (SELECT customer_id FROM customer)
