from machine import I2C, Pin
from time import sleep, time
import sys

from libs.servo import Servo
from libs.ssd1306 import SSD1306_I2C
import libs.DFRobot_AHT20 as DFRobot_AHT20

# Parâmetros térmicos - Perfil único otimizado (PLA + PETG, fluxo PTC a ~45°)
TEMP_ON = 50.0       # Liga o PTC ao cair para 50.0 °C
TEMP_OFF = 52.5      # Desliga o PTC em 52.5 °C (mantém média ~51.3 °C, seguro p/ PLA)
TEMP_MEDIO = 50.5    # Temperatura mínima para liberar purga de umidade

# Segurança térmica em 2 níveis
TEMP_ALERTA = 56.0   # Nível 1: desliga PTC e força exaustor até voltar a TEMP_OFF
TEMP_CRITICA = 60.0  # Nível 2: corte de emergência definitivo (possível falha física)

# Parâmetros de umidade e ciclo do exaustor
HUM_ON = 22               # Liga o exaustor acima de 22% (se temp >= TEMP_MEDIO)
HUM_OFF = 18              # Desliga o exaustor antes do tempo máximo se atingir 18%
EXAUSTOR_MAX_TIME = 60    # Tempo máximo de cada purga (segundos)
EXAUSTOR_COOLDOWN = 300   # Intervalo fechado entre purgas (5 min) para extrair umidade

SERVO_OPEN = 50
SERVO_CLOSE = 148

MAX_FALHAS_SENSOR = 5  # Tolerância a ruído pontual no I2C antes de abortar

ptc_ligado = False
exaustor_ligado = False
alerta_termico = False
exaustor_inicio = 0
exaustor_ultimo_fim = None  # None permite a primeira purga assim que atingir TEMP_MEDIO
falhas_sensor = 0

# Servo motor
servo=Servo(pin=15)

# Animação
spinner_frames = ["|", "/", "-", "\\"]
spinner_idx = 0


# Functions de controle
def ligar_ptc():
    ptc.value(1)


def desligar_ptc():
    ptc.value(0)


def ligar_exaustor():
    servo.move(SERVO_OPEN) # abrir duto
    sleep(1)
    exaustor.value(1)


def desligar_exaustor():
    exaustor.value(0)
    servo.move(SERVO_CLOSE) # fechar duto
    sleep(1)


i2c = I2C(0, sda=Pin(16), scl=Pin(17))
print("Scan i2c:", i2c.scan())
pin = Pin("LED", Pin.OUT)

exaustor = Pin(22, Pin.OUT)
ptc = Pin(20, Pin.OUT)
exaustor.value(0)
ptc.value(0)


# Iniciar display
try:
    oled = SSD1306_I2C(width=128, height=64, i2c=i2c)
except Exception as e:
    print("Erro ao iniciar o display:", e)
    sys.exit(1)


# Iniciar sensor AHT20
try:
    sensor_AHT20 = DFRobot_AHT20.DFRobot_AHT20(i2c)

    if sensor_AHT20.begin() != True:
        print("Failed to start sensor")
        sys.exit(1)
except Exception as e:
    print("Erro ao iniciar o sensor AHT20:", e)
    sys.exit(1)


# Lê temperatura e umidade do AHT20 (retorna None em falha pontual de I2C)
def read_AHT20():
    try:
        if not sensor_AHT20.start_measurement_ready():
            return None, None

        temperature = sensor_AHT20.get_temperature_C()
        humidity = sensor_AHT20.get_humidity_RH()
        print(f"Temperatura: {temperature:.1f}C, Umidade: {humidity:.1f}%")
        return temperature, humidity

    except Exception as e:
        print("Erro leitura sensor:", e)
        return None, None


try:
    servo.move(SERVO_CLOSE)  # Iniciar com duto fechado para aquecer rápido
    inicio = time()

    while True:
        temperatura, umidade = read_AHT20()

        # Tolerância a falhas pontuais de leitura (ex.: ruído ao chavear o PTC)
        if temperatura is None:
            falhas_sensor += 1
            if falhas_sensor >= MAX_FALHAS_SENSOR:
                raise RuntimeError("Falha consecutiva na leitura do sensor AHT20")
            sleep(1)
            continue
        falhas_sensor = 0

        agora = time()

        # --------------------
        # SEGURANÇA TÉRMICA (2 NÍVEIS)
        # --------------------

        # Nível 2: Corte crítico definitivo (ex.: relé/MOSFET travado ligado)
        if temperatura >= TEMP_CRITICA:
            print(f"CORTE CRÍTICO: temperatura atingiu {temperatura:.1f}C (>= {TEMP_CRITICA}C)")
            desligar_ptc()
            ptc_ligado = False

            oled.fill(0)
            oled.text("ERRO SEGURANCA!", 0, 0)
            oled.text(f"Temp: {temperatura:.1f}C", 0, 16)
            oled.text(f"Limite: {TEMP_CRITICA:.1f}C", 0, 28)
            oled.text("Sistema parado.", 0, 44)
            oled.show()
            break

        # Nível 1: Alívio ativo de inércia térmica sem interromper a secagem
        if temperatura >= TEMP_ALERTA and not alerta_termico:
            alerta_termico = True
            print(f"ALERTA TÉRMICO ({temperatura:.1f}C): resfriando com exaustor...")
            if ptc_ligado:
                desligar_ptc()
                ptc_ligado = False
            if not exaustor_ligado:
                ligar_exaustor()
                exaustor_ligado = True
                exaustor_inicio = agora

        elif alerta_termico and temperatura <= TEMP_OFF:
            alerta_termico = False
            print("Temperatura normalizada, retomando ciclo normal")
            if exaustor_ligado:
                desligar_exaustor()
                exaustor_ligado = False
                exaustor_ultimo_fim = time()

        # --------------------
        # CONTROLE DO PTC E EXAUSTOR (OPERAÇÃO NORMAL)
        # --------------------

        if not alerta_termico:
            # Histerese do aquecedor PTC (50.0 °C a 52.5 °C)
            if not ptc_ligado and temperatura <= TEMP_ON:
                ligar_ptc()
                ptc_ligado = True
                print("PTC LIGADO")

            elif ptc_ligado and temperatura >= TEMP_OFF:
                desligar_ptc()
                ptc_ligado = False
                print("PTC DESLIGADO")

            # Verifica se o exaustor ainda está no intervalo fechado (cooldown de 5 min)
            em_cooldown = (
                exaustor_ultimo_fim is not None
                and (agora - exaustor_ultimo_fim) < EXAUSTOR_COOLDOWN
            )

            # Só abre purga se aquecido (>= TEMP_MEDIO), úmido (>= HUM_ON) e fora do cooldown
            if (
                not exaustor_ligado
                and not em_cooldown
                and umidade >= HUM_ON
                and temperatura >= TEMP_MEDIO
            ):
                ligar_exaustor()
                exaustor_ligado = True
                exaustor_inicio = time()
                print("EXAUSTOR LIGADO")

            elif exaustor_ligado:
                tempo_ligado = agora - exaustor_inicio

                # Fecha quando a umidade baixa (<= 18%) ou ao atingir o teto de 60s
                if umidade <= HUM_OFF or tempo_ligado >= EXAUSTOR_MAX_TIME:
                    desligar_exaustor()
                    exaustor_ligado = False
                    exaustor_ultimo_fim = time()
                    print("EXAUSTOR DESLIGADO (iniciando cooldown)")

        # --------------------
        # ATUALIZAÇÃO DO OLED (frame único sem piscar)
        # --------------------

        oled.fill(0)
        oled.text(f"Temp: {temperatura:.1f}C", 0, 0)
        oled.text(f"Umid: {umidade:.1f}%", 0, 10)
        oled.text(f"PTC: {'ON' if ptc_ligado else 'OFF'}", 0, 25)

        if alerta_termico:
            oled.text("Exaust: ALERTA", 0, 35)
        else:
            oled.text(f"Exaustor: {'ON' if exaustor_ligado else 'OFF'}", 0, 35)

        # Tempo total de execução no formato HH:MM:SS
        tempo_total = time() - inicio
        horas = int(tempo_total // 3600)
        minutos = int((tempo_total % 3600) // 60)
        segundos = int(tempo_total % 60)
        oled.text(f"Tempo: {horas:02d}:{minutos:02d}:{segundos:02d}", 0, 45)

        # Animação de atividade
        oled.text(spinner_frames[spinner_idx], 120, 54)
        spinner_idx = (spinner_idx + 1) % len(spinner_frames)

        oled.show()

        sleep(1)

finally:
    print("Desligando PTC e Exaustor...")
    desligar_ptc()
    if exaustor_ligado:
        desligar_exaustor()
        print("EXAUSTOR DESLIGADO")
    else:
        servo.move(SERVO_CLOSE)
        sleep(0.5)
    servo.stop()