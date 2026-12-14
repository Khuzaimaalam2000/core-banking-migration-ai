SELECT
    trim(LN_REF) AS loan_id,
    'CU' || CAST(CUST_NO AS VARCHAR) AS customer_id,
    CASE upper(trim(LN_PROD)) WHEN 'PL' THEN 'PERSONAL' WHEN 'HL' THEN 'MORTGAGE' WHEN 'AL' THEN 'AUTO' END AS product_type,
    CAST(ORIG_AMT AS DECIMAL(18,2)) AS principal_amount,
    CAST(OS_AMT AS DECIMAL(18,2)) AS outstanding_balance,
    CAST(INT_RT * 100 AS DECIMAL(9,4)) AS interest_rate,
    CASE upper(trim(CCY_CD)) WHEN '840' THEN 'USD' WHEN '826' THEN 'GBP' WHEN '784' THEN 'AED'
         WHEN '586' THEN 'PKR' WHEN '682' THEN 'SAR' WHEN '978' THEN 'EUR' ELSE upper(trim(CCY_CD)) END AS currency,
    CAST(DISB_DT AS DATE) AS start_date,
    CAST(CAST(DISB_DT AS DATE) + to_months(TENOR_MTHS) AS DATE) AS maturity_date,
    CASE WHEN upper(trim(WO_FLG)) = 'Y' THEN 'WRITTEN_OFF' WHEN OS_AMT = 0 THEN 'CLOSED'
         WHEN DPD > 0 THEN 'OVERDUE' ELSE 'CURRENT' END AS loan_status
FROM legacy.LNMAST
WHERE 'CU' || CAST(CUST_NO AS VARCHAR) IN (SELECT customer_id FROM customer)
