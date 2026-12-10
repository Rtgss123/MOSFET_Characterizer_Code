#include <stdint.h>

// STM32G474RE 2-sweep MOSFET characterization:
// 1) TRANSFER: DAC1 drain held at DRAIN_MAX_CODE, DAC2 gate 0..1090.
// 2) OUTPUT:   DAC1 drain swept repeatedly for four fixed DAC2 gate codes.
// At about 70 mA, stop ONLY the active sweep and advance to the next.
// At about 80 mA, turn both DAC outputs off and HALT all measurements.

#define REG32(addr) (*(volatile uint32_t *)(addr))
#define RCC_AHB2ENR  REG32(0x4002104CUL)
#define RCC_APB1ENR2 REG32(0x4002105CUL)
#define GPIOA_MODER  REG32(0x48000000UL)
#define GPIOA_OTYPER REG32(0x48000004UL)
#define GPIOA_PUPDR  REG32(0x4800000CUL)
#define GPIOA_BSRR   REG32(0x48000018UL)
#define GPIOA_AFRL   REG32(0x48000020UL)
#define GPIOB_MODER  REG32(0x48000400UL)
#define GPIOB_PUPDR  REG32(0x4800040CUL)
#define DAC1_CR      REG32(0x50000800UL)
#define DAC1_DHR12R1 REG32(0x50000808UL)
#define DAC1_MCR     REG32(0x5000083CUL)
#define DAC2_CR      REG32(0x50000C00UL)
#define DAC2_DHR12R1 REG32(0x50000C08UL)
#define DAC2_MCR     REG32(0x50000C3CUL)
#define ADC1_ISR     REG32(0x50000000UL)
#define ADC1_CR      REG32(0x50000008UL)
#define ADC1_CFGR    REG32(0x5000000CUL)
#define ADC1_SMPR1   REG32(0x50000014UL)
#define ADC1_SMPR2   REG32(0x50000018UL)
#define ADC1_SQR1    REG32(0x50000030UL)
#define ADC1_DR      REG32(0x50000040UL)
#define ADC1_DIFSEL  REG32(0x500000B0UL)
#define ADC12_CCR    REG32(0x50000308UL)
#define LPUART1_CR1  REG32(0x40008000UL)
#define LPUART1_CR2  REG32(0x40008004UL)
#define LPUART1_CR3  REG32(0x40008008UL)
#define LPUART1_BRR  REG32(0x4000800CUL)
#define LPUART1_ISR  REG32(0x4000801CUL)
#define LPUART1_TDR  REG32(0x40008028UL)
#define LPUART1_PRESC REG32(0x4000802CUL)
#define SYST_CSR     REG32(0xE000E010UL)
#define SYST_RVR     REG32(0xE000E014UL)
#define SYST_CVR     REG32(0xE000E018UL)

#define CPU_HZ             16000000UL
#define UART_BAUD          115200UL
#define DRAIN_MAX_CODE     4085U
#define GATE_MAX_CODE      1091U
#define DRAIN_CODE_STEP    10U

// Four gate settings, all in the 2.55-2.70 V range.
// DAC2 codes 1031, 1051, 1071, 1090 produce about
// 2.551, 2.601, 2.650, 2.697 V after gate amplifier.
// These are NOMINAL outputs; ADC A3 records actual gate voltage.
// WARNING: Higher gate settings increase drain current.
// Verify external current limiting before running these sweeps.
static const uint16_t OUTPUT_GATE_CODES[] = {

		1051U, 1056U, 1061U, 1066U

};
#define OUTPUT_GATE_COUNT (sizeof(OUTPUT_GATE_CODES) / sizeof(OUTPUT_GATE_CODES[0]))
#define ADC_AVERAGES       8U
#define SETTLE_MS          1U
#define ADC_GAP_MS         1U
#define POINT_GAP_MS       1U
// Calibrated with ADC Vref=3.272 V, gain=25.762, shunt=1.06 ohm,
// and raw offset=4.8647 counts. Limits are calibration-dependent.
// 70 mA -> 2397.21 ADC counts; code 2397 stops the active sweep.
// 80 mA -> 2738.98 ADC counts; code 2739 triggers emergency shutdown.
#define CURRENT_SWEEP_STOP_ADC_RAW 1978U
#define CURRENT_GUARD_ADC_RAW      2260U

#define ADC_CURRENT_CH 1U
#define ADC_VDS_CH     2U
#define ADC_VGS_CH     15U

static void systick_init(void)
{
    SYST_CSR = 0U;
    SYST_RVR = CPU_HZ / 1000U - 1U;
    SYST_CVR = 0U;
    SYST_CSR = 5U;
}
static void delay_ms(uint32_t ms)
{
    while (ms--) { while ((SYST_CSR & (1UL << 16)) == 0U) { } }
}
static void lpuart1_init(void)
{
    GPIOA_MODER = (GPIOA_MODER & ~(3UL << 4)) | (2UL << 4);
    GPIOA_OTYPER &= ~(1UL << 2);
    GPIOA_PUPDR &= ~(3UL << 4);
    GPIOA_AFRL = (GPIOA_AFRL & ~(15UL << 8)) | (12UL << 8);
    RCC_APB1ENR2 |= 1UL;
    (void)RCC_APB1ENR2;
    LPUART1_CR1 = 0U;
    LPUART1_CR2 = 0U;
    LPUART1_CR3 = 0U;
    LPUART1_PRESC = 0U;
    LPUART1_BRR = (256UL * CPU_HZ + UART_BAUD / 2U) / UART_BAUD;
    LPUART1_CR1 = (1UL << 3) | 1UL;
    while ((LPUART1_ISR & (1UL << 21)) == 0U) { }
}
static void uart_char(char c)
{
    while ((LPUART1_ISR & (1UL << 7)) == 0U) { }
    LPUART1_TDR = (uint8_t)c;
}
static void uart_text(const char *s) { while (*s) { uart_char(*s++); } }
static void uart_uint(uint32_t n)
{
    char rev[10];
    uint32_t i = 0U;
    do { rev[i++] = (char)('0' + n % 10U); n /= 10U; } while (n);
    while (i) { uart_char(rev[--i]); }
}
static void adc1_init(void)
{
    ADC12_CCR = (ADC12_CCR & ~(3UL << 16)) | (1UL << 16);
    ADC1_CFGR = 1UL << 31;
    ADC1_DIFSEL &= ~((1UL << ADC_CURRENT_CH) |
                     (1UL << ADC_VDS_CH) | (1UL << ADC_VGS_CH));
    ADC1_SQR1 = ADC_CURRENT_CH << 6;
    ADC1_SMPR1 = (ADC1_SMPR1 & ~((7UL << 3) | (7UL << 6))) |
                  (7UL << 3) | (7UL << 6);
    ADC1_SMPR2 = (ADC1_SMPR2 & ~(7UL << 15)) | (7UL << 15);
    ADC1_CR &= ~(1UL << 29);
    ADC1_CR |= 1UL << 28;
    delay_ms(2);
    ADC1_CR &= ~(1UL << 30);
    ADC1_CR |= 1UL << 31;
    while (ADC1_CR & (1UL << 31)) { }
    delay_ms(1);
    ADC1_ISR = 1UL;
    ADC1_CR |= 1UL;
    while ((ADC1_ISR & 1UL) == 0U) { }
}
static uint16_t adc1_single_conversion(void)
{
    ADC1_ISR = (1UL << 2) | (1UL << 3) | (1UL << 4);
    ADC1_CR |= 1UL << 2;
    while ((ADC1_ISR & (1UL << 2)) == 0U) { }
    return (uint16_t)(ADC1_DR & 0x0FFFUL);
}
static uint32_t adc1_read_sum(uint32_t channel)
{
    ADC1_SQR1 = channel << 6;
    (void)adc1_single_conversion();
    uint32_t total = 0U;
    for (uint32_t i = 0; i < ADC_AVERAGES; ++i) {
        total += adc1_single_conversion();
    }
    return total;
}
static void dacs_init(void)
{
    DAC1_CR &= ~1UL;
    DAC2_CR &= ~1UL;
    DAC1_CR &= ~(1UL << 2);
    DAC2_CR &= ~(1UL << 2);
    DAC1_MCR = (DAC1_MCR & ~7UL) | 2UL;
    DAC2_MCR = (DAC2_MCR & ~7UL) | 2UL;
    DAC1_DHR12R1 = 0U;
    DAC2_DHR12R1 = 0U;
    DAC1_CR |= 1UL;
    GPIOA_MODER = (GPIOA_MODER & ~(3UL << 12)) | (3UL << 12);
    DAC2_CR |= 1UL;
    delay_ms(1);
}
static void safe_outputs_off(void)
{
    DAC1_DHR12R1 = 0U;
    DAC2_DHR12R1 = 0U;
}
static void send_header(void)
{
    uart_text("dac1_code,dac2_code,current_adc_raw,vds_adc_raw,vgs_adc_raw\r\n");
}
static void send_row(uint32_t d1, uint32_t d2,
                     uint32_t a0, uint32_t a1, uint32_t a3)
{
    uart_uint(d1); uart_char(',');
    uart_uint(d2); uart_char(',');
    uart_uint(a0); uart_char(',');
    uart_uint(a1); uart_char(',');
    uart_uint(a3); uart_text("\r\n");
}
typedef enum {
    SAMPLE_RECORDED = 0,   // point saved; continue this sweep
    SAMPLE_SWEEP_LIMIT,    // >= 70 mA: stop this sweep and move to the next
    SAMPLE_HARD_TRIP       // >= 80 mA: stop every sweep and latch off
} sample_status_t;

static sample_status_t sample_and_send(uint32_t drain_code, uint32_t gate_code)
{
    // Caller has already set DACs and waited SETTLE_MS.
    // Check each A0 sample against the 80 mA emergency limit, rather
    // than waiting for the average of eight samples to finish.
    ADC1_SQR1 = ADC_CURRENT_CH << 6;
    (void)adc1_single_conversion();
    uint32_t a0sum = 0U;
    for (uint32_t i = 0U; i < ADC_AVERAGES; ++i) {
        uint32_t reading = adc1_single_conversion();
        if (reading >= CURRENT_GUARD_ADC_RAW) {
            safe_outputs_off();
            uart_text("TRIP_CURRENT_LIMIT\r\n");
            return SAMPLE_HARD_TRIP;
        }
        a0sum += reading;
    }

    uint32_t a0raw = (a0sum + ADC_AVERAGES / 2U) / ADC_AVERAGES;

    // 70 mA is a normal sweep endpoint, NOT a global current-limit trip.
    if (a0raw >= CURRENT_SWEEP_STOP_ADC_RAW) {
        safe_outputs_off();
        return SAMPLE_SWEEP_LIMIT;
    }

    delay_ms(ADC_GAP_MS);
    uint32_t a1sum = adc1_read_sum(ADC_VDS_CH);
    delay_ms(ADC_GAP_MS);
    uint32_t a3sum = adc1_read_sum(ADC_VGS_CH);
    uint32_t a1raw = (a1sum + ADC_AVERAGES / 2U) / ADC_AVERAGES;
    uint32_t a3raw = (a3sum + ADC_AVERAGES / 2U) / ADC_AVERAGES;
    send_row(drain_code, gate_code, a0raw, a1raw, a3raw);
    delay_ms(POINT_GAP_MS);
    return SAMPLE_RECORDED;
}

int main(void)
{
    RCC_AHB2ENR |= (1UL << 0) | (1UL << 1) | (1UL << 13) |
                   (1UL << 16) | (1UL << 17);
    (void)RCC_AHB2ENR;
    GPIOA_MODER |= (3UL << 0) | (3UL << 2); // PA0, PA1 ADC
    GPIOA_PUPDR &= ~((3UL << 0) | (3UL << 2));
    GPIOB_MODER |= 3UL << 0; // PB0 ADC
    GPIOB_PUPDR &= ~(3UL << 0);
    GPIOA_MODER |= 3UL << 8; // PA4 DAC1
    GPIOA_PUPDR &= ~(3UL << 8);
    GPIOA_BSRR = 1UL << 22; // PA6 low before DAC enabling
    GPIOA_MODER = (GPIOA_MODER & ~(3UL << 12)) | (1UL << 12);
    GPIOA_OTYPER &= ~(1UL << 6);
    GPIOA_PUPDR &= ~(3UL << 12);
    GPIOA_MODER = (GPIOA_MODER & ~(3UL << 10)) | (1UL << 10); // LED PA5
    GPIOA_OTYPER &= ~(1UL << 5);
    GPIOA_BSRR = 1UL << 5;

    systick_init();
    lpuart1_init();
    adc1_init();
    dacs_init();

    // TRANSFER: fixed drain, DAC2 gate sweep.
    DAC1_DHR12R1 = DRAIN_MAX_CODE;
    DAC2_DHR12R1 = 0U;
    delay_ms(50);
    uart_text("BEGIN_TRANSFER\r\n");
    send_header();
    for (uint32_t gate = 0U; gate <= GATE_MAX_CODE; ++gate) {
        DAC2_DHR12R1 = gate;
        delay_ms(SETTLE_MS);
        sample_status_t result = sample_and_send(DRAIN_MAX_CODE, gate);
        if (result == SAMPLE_HARD_TRIP) {
            uart_text("END_TRANSFER\r\nALL_SWEEPS_DONE\r\n");
            while (1) { }
        }
        if (result == SAMPLE_SWEEP_LIMIT) {
            break; // end transfer, then advance to the output sweeps
        }
    }
    uart_text("END_TRANSFER\r\n");

    // sweep DAC1 for each fixed DAC2 gate value.
    DAC1_DHR12R1 = 0U;
    DAC2_DHR12R1 = 0U;
    delay_ms(SETTLE_MS);

    for (uint32_t g = 0U; g < OUTPUT_GATE_COUNT; ++g) {
        uint32_t fixed_gate = (uint32_t)OUTPUT_GATE_CODES[g];

        // Start with drain at zero BEFORE raising the gate.
        DAC1_DHR12R1 = 0U;
        delay_ms(SETTLE_MS);
        DAC2_DHR12R1 = fixed_gate;
        delay_ms(SETTLE_MS);

        uart_text("BEGIN_OUTPUT,");
        uart_uint(fixed_gate);
        uart_text("\r\n");
        send_header();

        uint32_t stopped_at_70ma = 0U;
        for (uint32_t drain = 0U; drain <= DRAIN_MAX_CODE;
             drain += DRAIN_CODE_STEP) {
            DAC1_DHR12R1 = drain;
            delay_ms(SETTLE_MS);
            sample_status_t result = sample_and_send(drain, fixed_gate);
            if (result == SAMPLE_HARD_TRIP) {
                // The trip handler already commanded both DACs to zero.
                uart_text("END_OUTPUT,");
                uart_uint(fixed_gate);
                uart_text("\r\nALL_SWEEPS_DONE\r\n");
                while (1) { }
            }
            if (result == SAMPLE_SWEEP_LIMIT) {
                stopped_at_70ma = 1U;
                break; // finish this curve and advance to next gate
            }
        }

        // Include exact maximum code only when we have NOT hit 70 mA.
        if (!stopped_at_70ma &&
            (DRAIN_MAX_CODE % DRAIN_CODE_STEP) != 0U) {
            DAC1_DHR12R1 = DRAIN_MAX_CODE;
            delay_ms(SETTLE_MS);
            sample_status_t result = sample_and_send(DRAIN_MAX_CODE, fixed_gate);
            if (result == SAMPLE_HARD_TRIP) {
                uart_text("END_OUTPUT,");
                uart_uint(fixed_gate);
                uart_text("\r\nALL_SWEEPS_DONE\r\n");
                while (1) { }
            }
            // SAMPLE_SWEEP_LIMIT at the last point needs no special
            // handling: the next step is END_OUTPUT anyway.
        }

        // Return drain to zero between curves.
        DAC1_DHR12R1 = 0U;
        delay_ms(SETTLE_MS);
        uart_text("END_OUTPUT,");
        uart_uint(fixed_gate);
        uart_text("\r\n");
    }

    uart_text("ALL_SWEEPS_DONE\r\n");

    // Preserve the previous post-sweep behavior:
    // drain at zero and gate held at code 1090.
    DAC1_DHR12R1 = 0U;
    DAC2_DHR12R1 = GATE_MAX_CODE;
    while (1) { }
}
